"""Read one complete UTC day of OCI cost using the existing instance-principal SDK."""
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
import re
import subprocess
import sys

AUTH_SOURCE = "oci-instance-principal"
INGESTION_LAG_HOURS = 48
PAGE_SIZE = 10
MAX_PAGES = 4
QUERY_TIMEOUT = 55
CURRENCIES = frozenset(
    "AED AUD BRL CAD CHF CLP CNY COP CZK DKK EUR GBP HKD HUF IDR ILS INR JPY KRW MXN MYR "
    "NOK NZD PEN PHP PLN QAR RON SAR SEK SGD THB TRY TWD USD ZAR".split()
)
FAILURES = frozenset((
    "sdk-unavailable", "query-failed", "query-timeout", "not-authorized",
    "not-authorized-or-not-found", "rate-limited", "provider-unavailable",
    "home-region-unverified", "incomplete-pagination", "empty-usage", "usage-shape",
))
AMOUNT = re.compile(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,30})?")


def describe():
    return {"name": "adapter_oci_usage", "kind": "oci-usage", "network": True}


def run(params=None):
    if (params or {}).get("mode", "offline") != "live":
        return {"status": "offline", "reason": "live-query-not-requested"}
    return query()


def clock():
    return datetime.now(timezone.utc)


def utc_time(value):
    if isinstance(value, str):
        if "T" not in value or not value.endswith(("Z", "+00:00")):
            return None
        try:
            value = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
        except ValueError:
            return None
    return value.astimezone(timezone.utc) if isinstance(value, datetime) and value.utcoffset() == timedelta(0) else None


def utc_text(value):
    return value.isoformat().replace("+00:00", "Z")


def period_for(started):
    end = started.replace(hour=0, minute=0, second=0, microsecond=0)
    return end - timedelta(days=1), end


def freshness(period_end, queried):
    boundary = period_end + timedelta(hours=INGESTION_LAG_HOURS)
    return {
        "ingestion_lag_hours": INGESTION_LAG_HOURS,
        "ingestion_window_ends_at": utc_text(boundary),
        "state_at_query": "provisional" if queried < boundary else "past-ingestion-window",
    }


def report(reason, *, started=None, ended=None, http_status=None):
    if started is None:
        start = end = None
    else:
        start, end = period_for(started)
    return {
        "status": "unknown", "reason": reason, "auth_source": AUTH_SOURCE,
        "provider_status": http_status, "period_start": utc_text(start) if start else None,
        "period_end": utc_text(end) if end else None,
        "query_started_at": utc_text(started) if started else None, "queried_at": utc_text(ended) if ended else None,
        "currency": None, "amount": None, "spend_usd": None,
        "pagination_complete": False, "freshness": None,
    }


def http_reason(status):
    if status in (401, 403):
        return "not-authorized"
    if status == 404:
        return "not-authorized-or-not-found"
    if status == 429:
        return "rate-limited"
    if type(status) is int and 500 <= status <= 599:
        return "provider-unavailable"
    return "query-failed"


def parse_items(items, *, started, ended, page_count):
    start, end = period_for(started)
    if ended < started:
        return report("usage-shape", started=started, ended=ended, http_status=200)
    if not items:
        return report("empty-usage", started=started, ended=ended, http_status=200)
    currency = getattr(items[0], "currency", None)
    try:
        if currency not in CURRENCIES:
            raise ValueError
        with localcontext() as context:
            context.prec = 80
            amount = Decimal(0)
            for item in items:
                value = item.computed_amount
                if type(value) not in (int, float, Decimal):
                    raise ValueError
                value = Decimal(str(value))
                if (item.currency != currency or utc_time(item.time_usage_started) != start
                        or utc_time(item.time_usage_ended) != end or not value.is_finite()
                        or abs(value) >= Decimal("1e18") or value.as_tuple().exponent < -30):
                    raise ValueError
                amount += value
            amount_text = format(abs(amount) if not amount else amount, "f")
            if not AMOUNT.fullmatch(amount_text):
                raise ValueError
    except (AttributeError, InvalidOperation, TypeError, ValueError):
        return report("usage-shape", started=started, ended=ended, http_status=200)
    return {
        "status": "ok", "reason": None, "auth_source": AUTH_SOURCE, "provider_status": 200,
        "currency": currency, "amount": amount_text, "spend_usd": amount_text if currency == "USD" else None,
        "period_start": utc_text(start), "period_end": utc_text(end),
        "query_started_at": utc_text(started), "queried_at": utc_text(ended),
        "pagination_complete": True, "page_count": page_count, "row_count": len(items),
        "freshness": freshness(end, ended),
    }


def fetch_complete_usage(fetch, *, started, clock_now=clock):
    """Read bounded SDK pages within one UTC period, rejecting partial aggregates."""
    start, end = period_for(started)
    items = []
    seen = set()
    token = None
    for page in range(1, MAX_PAGES + 1):
        response = fetch(start, end, token)
        status = getattr(response, "status", None)
        if type(status) is not int or status != 200:
            return report(http_reason(status), started=started, ended=clock_now(), http_status=status)
        rows = getattr(getattr(response, "data", None), "items", None)
        headers = getattr(response, "headers", None)
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE or not callable(getattr(headers, "get", None)):
            return report("usage-shape", started=started, ended=clock_now(), http_status=200)
        items.extend(rows)
        token = headers.get("opc-next-page")
        if token in (None, ""):
            return parse_items(items, started=started, ended=clock_now(), page_count=page)
        if not isinstance(token, str) or not token or len(token) > 2048 or token in seen:
            break
        seen.add(token)
    return report("incomplete-pagination", started=started, ended=clock_now(), http_status=200)


def sdk_query():
    try:
        import oci
    except ImportError:
        return report("sdk-unavailable")
    started = None
    try:
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        options = {"signer": signer, "timeout": (4, 8), "retry_strategy": oci.retry.NoneRetryStrategy()}
        identity = oci.identity.IdentityClient({"region": signer.region}, **options)
        subscriptions = identity.list_region_subscriptions(signer.tenancy_id)
        regions = subscriptions.data
        if not isinstance(regions, list) or not 1 <= len(regions) <= 100 or subscriptions.headers.get("opc-next-page"):
            return report("home-region-unverified")
        home = [region.region_name for region in regions if region.is_home_region is True]
        if len(home) != 1 or not isinstance(home[0], str) or not re.fullmatch(r"[a-z0-9-]{4,32}", home[0]):
            return report("home-region-unverified")
        usage = oci.usage_api.UsageapiClient({"region": home[0]}, **options)

        def fetch(start, end, token):
            details = oci.usage_api.models.RequestSummarizedUsagesDetails(
                tenant_id=signer.tenancy_id, time_usage_started=start, time_usage_ended=end,
                granularity="DAILY", query_type="COST",
            )
            page = {} if token is None else {"page": token}
            return usage.request_summarized_usages(details, limit=PAGE_SIZE, **page)

        started = clock()
        return fetch_complete_usage(fetch, started=started)
    except oci.exceptions.ServiceError as exc:
        return report(http_reason(exc.status), started=started, ended=clock(), http_status=exc.status)
    except Exception:
        # SDK diagnostics may include provider identities, request paths or response data.
        return report("query-failed", started=started, ended=clock())


def verified_receipt(result):
    """Check the shape and exact query provenance of a saved successful receipt."""
    if (not isinstance(result, dict) or result.get("status") != "ok" or result.get("auth_source") != AUTH_SOURCE
            or type(result.get("provider_status")) is not int or result.get("provider_status") != 200
            or result.get("pagination_complete") is not True):
        return False
    started = utc_time(result.get("query_started_at"))
    queried = utc_time(result.get("queried_at"))
    currency = result.get("currency")
    amount = result.get("amount")
    pages, rows = result.get("page_count"), result.get("row_count")
    if (started is None or queried is None or not timedelta(0) <= queried - started <= timedelta(seconds=QUERY_TIMEOUT)
            or not isinstance(currency, str) or currency not in CURRENCIES
            or not isinstance(amount, str) or not AMOUNT.fullmatch(amount)
            or type(pages) is not int or not 1 <= pages <= MAX_PAGES
            or type(rows) is not int or not 1 <= rows <= pages * PAGE_SIZE):
        return False
    start, end = period_for(started)
    return (utc_time(result.get("period_start")) == start and utc_time(result.get("period_end")) == end
            and result.get("freshness") == freshness(end, queried)
            and result.get("spend_usd") == (amount if currency == "USD" else None))


def query():
    interpreter = Path.home() / "commandos" / "venvs" / "oci" / "bin" / "python"
    options = {"PATH": os.defpath, "HOME": str(Path.home()), "LANG": "C.UTF-8"}
    try:
        command = [str(interpreter), "-I", "-B", str(Path(__file__).resolve()), "--sdk-worker"]
        process = subprocess.run(command, capture_output=True, text=True, timeout=QUERY_TIMEOUT, env=options)
        if process.returncode != 0:
            return report("query-failed")
        result = json.loads(process.stdout)
    except FileNotFoundError:
        return report("sdk-unavailable")
    except subprocess.TimeoutExpired:
        return report("query-timeout")
    except (OSError, ValueError):
        return report("query-failed")
    if verified_receipt(result):
        return result
    if isinstance(result, dict) and result.get("status") == "unknown" and result.get("reason") in FAILURES:
        status = result.get("provider_status")
        return report(result["reason"], started=utc_time(result.get("query_started_at")),
                      ended=utc_time(result.get("queried_at")),
                      http_status=status if type(status) is int and 100 <= status <= 599 else None)
    return report("usage-shape")


if __name__ == "__main__":
    if sys.argv[1:] != ["--sdk-worker"]:
        raise SystemExit(2)
    print(json.dumps(sdk_query(), allow_nan=False, sort_keys=True))

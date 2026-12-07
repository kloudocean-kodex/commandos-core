def frame(content):
    return f'<!doctype html><html><body><nav><a href="#overview">Overview</a></nav>{content}</body></html>'


def render(model):
    return frame('<h1 id="native-hq">Native HQ fixture</h1><nav><a href="#overview">Overview</a></nav>')

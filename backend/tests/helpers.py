from clearpath import forms


def press(browser, url, data, **more):
    """Send a form that has a hidden token (forms.py), as someone who opened its page first would."""
    token = "t" * 43
    for cookie in [c for c in browser.cookies.jar if c.name == forms.COOKIE]:
        browser.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)
    browser.cookies.set(forms.COOKIE, token)
    return browser.post(url, data={**data, forms.FIELD: token}, **more)


def remove(store, account_id):
    """ClearPath was removed, and everything with it."""
    store.unlink(account_id)
    store.delete_account(account_id)

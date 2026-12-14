"""A typo in the Controller URL was reported as a DNS failure.

REPORTED from the Connect form, with the Controller up and answering on the
very address being typed -- its own dashboard showing 1 host enrolled, 1 online,
0 critical:

    Controller URL: https//192.168.8.247:9000
    could not fetch the Controller's certificate:
      [Errno -2] Name or service not known

The colon is missing after `https`. What made that invisible was the helpful
guess that fills in a missing scheme:

    urlparse(url if "://" in url else "https://" + url)

"https//host" contains no "://", so the guess fires and builds
"https://https//host". urlparse reads the HOSTNAME as "https", and the DNS
lookup for a host called "https" fails with Errno -2. The operator is then
looking at their resolver, their firewall and their network for a mistake that
is four characters into the field in front of them.

The guess is worth keeping -- typing "192.168.8.247:9000" and getting https is
good. It just has to decline the one input it silently mangles, and say which
character is missing.

Run: pytest tests/test_a_url_missing_its_colon_is_not_a_dns_failure.py
"""
import pytest

from backend import controller_import as ci


@pytest.mark.parametrize("bad", [
    "https//192.168.8.247:9000",       # exactly what was typed
    "http//192.168.8.247:9000",
    "HTTPS//controller.example",       # the scheme is case-insensitive
    "https//controller.example/",
])
def test_a_scheme_without_its_colon_is_refused_by_name(bad):
    with pytest.raises(ci.ControllerImportError) as e:
        ci._with_scheme(bad)
    msg = str(e.value)
    assert "colon" in msg, f"the message does not say what is wrong: {msg}"
    assert "://" in msg, f"the message does not show the correct form: {msg}"
    # And it must not be mistakable for a network problem.
    for red_herring in ("Name or service not known", "Errno", "DNS", "resolve"):
        assert red_herring not in msg, (
            f"still reads as a network failure ({red_herring!r}): {msg}")


def test_the_message_offers_the_url_actually_meant():
    msg = str(pytest.raises(ci.ControllerImportError, ci._with_scheme,
                            "https//192.168.8.247:9000").value)
    assert "https://192.168.8.247:9000" in msg, (
        "it says the colon is missing but not where to put it")


@pytest.mark.parametrize("good,want", [
    ("https://192.168.8.247:9000", "https://192.168.8.247:9000"),
    ("http://192.168.8.247:9000", "http://192.168.8.247:9000"),
    # THE GUESS IS KEPT. A bare address still gets https, which is the whole
    # reason the guess exists; the fix must not cost that.
    ("192.168.8.247:9000", "https://192.168.8.247:9000"),
    ("controller.example", "https://controller.example"),
    ("  192.168.8.247:9000  ", "https://192.168.8.247:9000"),
])
def test_everything_that_worked_before_still_works(good, want):
    assert ci._with_scheme(good) == want


def test_an_empty_url_says_so_rather_than_guessing():
    for empty in ("", "   ", None):
        with pytest.raises(ci.ControllerImportError):
            ci._with_scheme(empty)


def test_fetching_a_certificate_refuses_the_typo_before_any_lookup(monkeypatch):
    """The refusal must come BEFORE the socket, or the DNS error wins the race.

    get_server_certificate is replaced by something that fails loudly: if the
    typo check happens after the guess, this is what the operator sees instead.
    """
    import ssl

    def _boom(*a, **k):
        raise AssertionError("a DNS lookup was attempted for a malformed URL")

    monkeypatch.setattr(ssl, "get_server_certificate", _boom)
    with pytest.raises(ci.ControllerImportError) as e:
        ci.fetch_server_cert("https//192.168.8.247:9000")
    assert "colon" in str(e.value)


def test_a_hostname_called_https_is_the_symptom_not_the_cause():
    """Pin the actual mechanism, so a future refactor cannot reintroduce it.

    If the guess ever runs on this input again, the parsed hostname becomes
    "https" -- that string is the fingerprint of this bug.
    """
    from urllib.parse import urlparse
    mangled = "https://" + "https//192.168.8.247:9000"
    assert urlparse(mangled).hostname == "https"     # what used to happen
    with pytest.raises(ci.ControllerImportError):
        ci._with_scheme("https//192.168.8.247:9000")  # what happens now

import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from clearpath.push import (
    Notification,
    Result,
    WebPushSender,
    b64,
    encrypt,
    new_private_key,
    private_key,
    unb64,
    usable_address,
    usable_keys,
)
from clearpath.store import Device

# The example in RFC 8291, section 5.
BROWSER = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"
NOTE = Notification("Title", "Body", "/", "alert")


def device(endpoint="https://fcm.googleapis.com/fcm/send/abc"):
    return Device("jane", "resident", endpoint, BROWSER, AUTH, "s", 0)


def test_encryption_matches_the_example_in_the_standard():
    result = encrypt(
        b"When I grow up, I want to be a watermelon",
        BROWSER,
        AUTH,
        key=private_key("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
        salt=unb64("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert b64(result) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_"
        "yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


def test_a_message_is_signed_for_its_push_service():
    seen = []
    http = httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(201)))
    sender = WebPushSender(new_private_key(), "https://clearpath.example", http)
    assert sender.send(device(), NOTE) is Result.SENT
    [request] = seen
    assert request.headers["content-encoding"] == "aes128gcm" and request.headers["ttl"]
    assert b"Title" not in request.content
    token, key = request.headers["authorization"].removeprefix("vapid t=").split(", k=")
    assert key == sender.public_key
    head, claims, signature = token.split(".")
    assert json.loads(unb64(claims))["aud"] == "https://fcm.googleapis.com"
    assert json.loads(unb64(claims))["sub"] == "https://clearpath.example"
    raw = unb64(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(key))
    public.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))


@pytest.mark.parametrize(
    ("status", "result"),
    [(201, Result.SENT), (404, Result.GONE), (410, Result.GONE), (429, Result.FAILED), (500, Result.FAILED), (302, Result.FAILED)],
)
def test_what_the_push_service_answers(status, result):
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status, headers={"location": "http://10.0.0.1/"})))
    assert WebPushSender(new_private_key(), "https://x.example", http).send(device(), NOTE) is result


def test_no_connection_is_a_failure():
    def broken(request):
        raise httpx.ConnectError("no")

    http = httpx.Client(transport=httpx.MockTransport(broken))
    assert WebPushSender(new_private_key(), "https://x.example", http).send(device(), NOTE) is Result.FAILED


@pytest.mark.parametrize(
    "address",
    [
        "https://fcm.googleapis.com/fcm/send/abc",
        "https://web.push.apple.com/QABC",
        "https://updates.push.services.mozilla.com/wpush/v2/x",
        "https://wns2-by3p.notify.windows.com/w/?token=x",
    ],
)
def test_real_push_services_are_allowed(address):
    assert usable_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "http://fcm.googleapis.com/x",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evil.example/fcm.googleapis.com",
        "https://evilpush.apple.com/x",
        "https://fcm.googleapis.com@evil.example/x",
        "https://user:pw@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://fcm.googleapis.com:bad/x",
        "https://notify.windows.com/x",
        "",
    ],
)
def test_nothing_else_is(address):
    assert not usable_address(address)


def test_keys_must_be_real():
    assert usable_keys(BROWSER, AUTH)
    assert not usable_keys("AAAA", AUTH)
    assert not usable_keys(BROWSER, "AAAA")
    assert not usable_keys("é", AUTH)

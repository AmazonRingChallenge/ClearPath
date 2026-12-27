import boto3
import pytest
from botocore.stub import ANY, Stubber

from clearpath.config import Settings
from clearpath.emails import SesEmailSender, clean_address, compose, make_email_sender


def ses():
    client = boto3.client("sesv2", region_name="us-east-2", aws_access_key_id="x", aws_secret_access_key="x")
    return client, Stubber(client)


def test_sends_through_ses_with_an_unsubscribe_button():
    client, stub = ses()
    # Stubber checks the request against SES's real API description.
    stub.add_response(
        "send_email",
        {"MessageId": "m1"},
        {
            "FromEmailAddress": "ClearPath <hello@clearpath.test>",
            "Destination": {"ToAddresses": ["jane@example.com"]},
            "Content": {
                "Simple": {
                    "Subject": ANY,
                    "Body": ANY,
                    "Headers": [
                        {"Name": "List-Unsubscribe", "Value": "<https://x.test/u?t=1>"},
                        {"Name": "List-Unsubscribe-Post", "Value": "List-Unsubscribe=One-Click"},
                    ],
                }
            },
        },
    )
    email = compose("jane@example.com", "Hello", ["Hi"], unsubscribe_url="https://x.test/u?t=1")
    with stub:
        assert SesEmailSender("hello@clearpath.test", client).send(email) is True


def test_a_refused_email_returns_false_and_keeps_the_address_out_of_the_logs(caplog):
    client, stub = ses()
    stub.add_client_error("send_email", "MessageRejected", "Email address is not verified: jane@example.com")
    with stub:
        assert SesEmailSender("hello@clearpath.test", client).send(compose("jane@example.com", "Hello", ["Hi"])) is False
    assert "SES refused it" in caplog.text and caplog.records[-1].reason == "MessageRejected"
    assert "jane@example.com" not in caplog.text


def test_not_set_up_means_no_sender():
    assert make_email_sender(Settings("s", None, None, None)) is None
    assert make_email_sender(Settings("s", None, None, None, email_from="a@b.test")) is None


def test_everything_in_an_email_is_escaped_and_in_both_versions():
    email = compose(
        "jane@example.com", "A <b>", ["1 < 2"], button=("Open", "https://x.test/?a=1&b=2"), footer=[("Stop", "https://x.test/s")]
    )
    assert "<b>" not in email.html and "1 &lt; 2" in email.html and "a=1&amp;b=2" in email.html
    assert "https://x.test/?a=1&b=2" in email.text and "Stop: https://x.test/s" in email.text
    assert "does not prevent falls" in email.text and "does not prevent falls" in email.html


@pytest.mark.parametrize("bad", ["", "jane", "jane@example", "a@b.com, c@d.com", "a@b.com\nBcc: c@d.com", "<a@b.com>", "a@b..com"])
def test_only_one_plain_address_is_accepted(bad):
    assert clean_address(bad) is None


def test_addresses_are_tidied():
    assert clean_address("  Jane.O'Hara+ring@Example.com ") == "jane.o'hara+ring@example.com"


def test_the_logo_is_shown_from_the_site_and_the_name_without_one():
    with_site = compose("jane@example.com", "Hello", ["Hi"], site="https://x.test")
    assert 'src="https://x.test/static/logo-email.png" alt="ClearPath"' in with_site.html
    assert "<img" not in compose("jane@example.com", "Hello", ["Hi"]).html

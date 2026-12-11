import pytest

from tests.support.email_code import _module

mail_mod = _module("mail")


@pytest.mark.parametrize(
    "toml, error",
    [
        ("", "'to' is not set"),
        ('to = "me"\nsmtp_host = "h"', "not an email address"),
        ('to = "me@x"', "'smtp_host' is not set"),
        ('to = "me@x"\nsmtp_host = "smtp.example.com"\nsmtp_security = "none"', "only for a mail server on this machine"),
        ('to = "me@x"\nsmtp_host = "h"\nsmtp_user = "u"', "set both"),
        ('to = "me@x"\nsmtp_host = "h"\nsmtp_port = "587"', "port number"),
    ],
)
def test_settings_are_checked(tmp_path, toml, error):
    (tmp_path / "config.toml").write_text(toml)
    with pytest.raises(mail_mod.ConfigError, match=error):
        mail_mod.load(tmp_path)


def test_settings_defaults(tmp_path):
    (tmp_path / "config.toml").write_text('to = "me@x"\nsmtp_host = "smtp.gmail.com"\nsmtp_port = 465\nsmtp_user = "u@gmail.com"\nsmtp_password = "p"')
    config = mail_mod.load(tmp_path)
    assert (config.security, config.sender) == ("ssl", "u@gmail.com")

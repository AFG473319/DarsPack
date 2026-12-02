"""Contract test for the feedback endpoint constants.

The feedback dialog falls back to these when settings omit an endpoint;
a typo here (http instead of https, a dropped path segment) silently
misroutes or disables feedback for a whole release build.
"""
from darspack import feedback_config


def test_feedback_endpoint_is_https():
    assert isinstance(feedback_config.FEEDBACK_ENDPOINT, str)
    assert feedback_config.FEEDBACK_ENDPOINT.startswith("https://")


def test_feedback_form_url_is_empty_or_https():
    # the in-app form URL may legitimately be empty (dialog falls back to
    # the POST endpoint); anything else must still be a real URL
    url = feedback_config.FEEDBACK_FORM_URL
    assert isinstance(url, str)
    assert url == "" or url.startswith("https://")

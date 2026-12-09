import vibe_core


def test_client_info_is_honest():
    assert vibe_core.CLIENT_INFO == {"name": "hermes-mistral-vibe", "version": vibe_core.__version__}

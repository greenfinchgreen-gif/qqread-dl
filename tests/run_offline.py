"""Run the local regression suite without network, external processes or retained reports."""
import sys
import tempfile
import unittest


def offline(event, args):
    if event.startswith("socket.") or event in ("subprocess.Popen", "os.startfile", "os.system"):
        raise AssertionError(f"离线测试禁止调用 {event}")


if __name__ == "__main__":
    sys.addaudithook(offline)
    import helpers

    with tempfile.TemporaryDirectory() as tmp:
        helpers.ARTIFACT_DIR = tmp
        suite = unittest.defaultTestLoader.loadTestsFromNames([
            "test_logged_in_logic", "test_mock_download", "test_rights_matrix",
            "test_b_flow_smoke", "test_gui_events", "test_local_output",
            "test_text_to_json",
        ])
        result = unittest.TextTestRunner().run(suite)
        sys.exit(0 if result.wasSuccessful() else 1)

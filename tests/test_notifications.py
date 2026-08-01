import time
import unittest
from unittest import mock

import notifications


class NotificationTests(unittest.TestCase):
    def test_no_url_or_disabled_sends_nothing(self):
        self.assertFalse(notifications.send_alert({}, "event", "message"))
        self.assertFalse(
            notifications.send_alert({"alert_webhook_url": ""}, "event", "message")
        )
        self.assertFalse(notifications.send_alert(
            {"alert_webhook_url": "https://hook.example/x", "alerts_enabled": False},
            "event",
            "message",
        ))

    def test_payload_formats(self):
        json_body, data, headers = notifications.build_payload(
            "discord", "share_stall", "msg", "error"
        )
        self.assertIn("content", json_body)
        json_body, data, headers = notifications.build_payload(
            "slack", "share_stall", "msg", "error"
        )
        self.assertIn("text", json_body)
        json_body, data, headers = notifications.build_payload(
            "ntfy", "share_stall", "msg", "error"
        )
        self.assertIsNone(json_body)
        self.assertEqual(data, b"msg")
        self.assertIn("Title", headers)
        json_body, data, headers = notifications.build_payload(
            "json", "share_stall", "msg", "error"
        )
        self.assertEqual(json_body["event"], "share_stall")
        self.assertEqual(json_body["level"], "error")

    @mock.patch("notifications.requests.post")
    def test_send_posts_in_background_with_timeout(self, post):
        post.return_value = mock.Mock(status_code=200)
        dispatched = notifications.send_alert(
            {"alert_webhook_url": "https://hook.example/x"},
            "block_found",
            "found!",
            "success",
        )
        self.assertTrue(dispatched)
        for _ in range(200):
            if post.called:
                break
            time.sleep(0.01)
        self.assertTrue(post.called)
        self.assertEqual(post.call_args.kwargs.get("timeout"), 10)
        self.assertFalse(post.call_args.kwargs.get("allow_redirects"))

    @mock.patch("notifications.requests.post")
    def test_webhook_failure_never_raises(self, post):
        post.side_effect = notifications.requests.exceptions.ConnectionError("down")
        logged = []
        dispatched = notifications.send_alert(
            {"alert_webhook_url": "https://hook.example/x"},
            "share_stall",
            "message",
            "error",
            lambda message, level: logged.append((message, level)),
        )
        self.assertTrue(dispatched)
        for _ in range(200):
            if logged:
                break
            time.sleep(0.01)
        self.assertTrue(logged)
        self.assertIn("failed", logged[0][0])


if __name__ == "__main__":
    unittest.main()

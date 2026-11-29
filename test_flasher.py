"""Protocol checks that do not require a CAN adapter."""

import argparse
import struct
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import Mock, call, patch

import flasher


class BoardIdTests(unittest.TestCase):
    def test_missing_new_id_prompts_until_valid_before_opening_bus(self):
        bus = Mock()
        with patch("builtins.input", side_effect=["256", "invalid", "0xff"]) as prompt, patch.object(
            flasher, "open_bus", return_value=bus
        ) as open_bus, patch.object(flasher, "set_board_id") as set_id, redirect_stderr(StringIO()) as stderr:
            events = Mock()
            events.attach_mock(prompt, "prompt")
            events.attach_mock(open_bus, "open_bus")
            self.assertEqual(flasher.main(["set-board-id", "--board-id", "3"]), 0)

        self.assertEqual([event[0] for event in events.mock_calls], ["prompt", "prompt", "prompt", "open_bus"])
        self.assertIn("board ID must be from 0 through 255", stderr.getvalue())
        self.assertIn("board ID must be an integer", stderr.getvalue())
        set_id.assert_called_once_with(bus, 3, 255, 1.0)
        bus.shutdown.assert_called_once_with()

    def test_explicit_new_id_zero_skips_prompt(self):
        bus = Mock()
        with patch("builtins.input") as prompt, patch.object(flasher, "open_bus", return_value=bus), patch.object(
            flasher, "set_board_id"
        ) as set_id:
            self.assertEqual(flasher.main(["set-board-id", "--board-id", "3", "--new-board-id", "0"]), 0)

        prompt.assert_not_called()
        set_id.assert_called_once_with(bus, 3, 0, 1.0)

    def test_canceling_prompt_exits_before_opening_bus(self):
        for error in (EOFError, KeyboardInterrupt):
            with self.subTest(error=error), patch("builtins.input", side_effect=error), patch.object(
                flasher, "open_bus"
            ) as open_bus, redirect_stderr(StringIO()) as stderr:
                self.assertEqual(flasher.main(["set-board-id", "--board-id", "3"]), 1)

            self.assertIn("Board ID change canceled", stderr.getvalue())
            open_bus.assert_not_called()

    def test_set_board_id_uses_current_id_for_command_and_reply(self):
        for current_id, request_id, reply_id in (
            (0, 0xB00005, 0xB10005),
            (255, 0xB0FF05, 0xB1FF05),
        ):
            reply = type("Reply", (), {
                "data": struct.pack("<BBIB", 0, current_id, 7, 7)
            })()
            with self.subTest(current_id=current_id), patch.object(
                flasher, "send_frame"
            ) as send, patch.object(
                flasher, "receive_reply", return_value=reply
            ) as receive, patch("builtins.print"):
                flasher.set_board_id(None, current_id, 7, 1.0)

            send.assert_called_once_with(None, request_id, b"\x07\x00\x00\x00")
            receive.assert_called_once_with(None, reply_id, 1.0)

    def test_set_board_id_reports_bootloader_rejection(self):
        for status, reason in (
            (1, "rejected the requested board ID"),
            (2, "could not configure the CAN filter"),
            (3, "could not save the new board ID"),
        ):
            reply = Mock(data=struct.pack("<BBIB", status, 3, 7, 3))
            with self.subTest(status=status), patch.object(flasher, "send_frame"), patch.object(
                flasher, "receive_reply", return_value=reply
            ), self.assertRaisesRegex(flasher.ToolError, reason):
                flasher.set_board_id(None, 3, 7, 1.0)


class StartFlashTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.clock = patch.object(flasher.time, "monotonic", side_effect=lambda: self.now)
        self.sleep = patch.object(flasher.time, "sleep", side_effect=self.advance_time)
        self.clock.start()
        self.sleep_mock = self.sleep.start()
        self.addCleanup(self.clock.stop)
        self.addCleanup(self.sleep.stop)

    def advance_time(self, seconds):
        self.now += seconds

    def no_reply(self, bus, reply_id, timeout):
        self.advance_time(timeout)
        raise flasher.ReplyTimeout("no reply")

    def test_reset_then_start_flash_sends_version_as_little_endian_word(self):
        reply = type("Reply", (), {"data": struct.pack("<II", 3, 1)})()
        with patch.object(flasher, "send_frame") as send, patch.object(
            flasher, "receive_reply", return_value=reply
        ) as receive:
            events = Mock()
            events.attach_mock(send, "send")
            events.attach_mock(self.sleep_mock, "sleep")
            events.attach_mock(receive, "receive")
            slot = flasher.start_flash(None, 3, 0x12345678, 1.0)

        self.assertEqual(slot, 1)
        self.assertEqual(events.mock_calls, [
            call.send(None, 0xA00300, b""),
            call.sleep(0.1),
            call.send(None, 0xB00301, b"\x78\x56\x34\x12"),
            call.receive(None, 0xB10301, 0.05),
        ])

    def test_start_flash_retries_timeouts_until_reply(self):
        reply = Mock(data=struct.pack("<II", 3, 1))
        for timeouts in (1, 2, 10):
            attempts = 0

            def receive_or_timeout(bus, reply_id, timeout):
                nonlocal attempts
                attempts += 1
                if attempts <= timeouts:
                    self.no_reply(bus, reply_id, timeout)
                return reply

            with self.subTest(timeouts=timeouts), patch.object(
                flasher, "send_frame"
            ) as send, patch.object(
                flasher, "receive_reply", side_effect=receive_or_timeout,
            ) as receive:
                self.assertEqual(flasher.start_flash(None, 3, 42, 1.0), 1)

            self.assertEqual(send.call_args_list, [call(None, 0xA00300, b"")] + [
                call(None, 0xB00301, struct.pack("<I", 42))
            ] * (timeouts + 1))
            self.assertEqual(receive.call_args_list, [
                call(None, 0xB10301, 0.05)
            ] * (timeouts + 1))

    def test_start_flash_detects_reply_after_slow_slot_erase(self):
        reply_at = 2.6  # Reset delay plus a 2.5-second erase.
        reply = Mock(
            data=struct.pack("<II", 3, 1),
            is_extended_id=True,
            arbitration_id=0xB10301,
        )

        def recv(timeout):
            if self.now + timeout >= reply_at:
                self.now = reply_at
                return reply
            self.advance_time(timeout)
            return None

        bus = Mock()
        bus.recv.side_effect = recv
        sends = []
        with patch.object(
            flasher, "send_frame",
            side_effect=lambda bus, frame_id, data: sends.append((self.now, frame_id)),
        ):
            self.assertEqual(flasher.start_flash(bus, 3, 42, 10.0), 1)

        self.assertAlmostEqual(self.now, reply_at)
        self.assertEqual(sends[0], (0.0, 0xA00300))
        self.assertGreater(len(sends), 10)
        self.assertTrue(all(sent_at < 1.1 for sent_at, _ in sends[1:]))

    def test_start_flash_gives_up_after_burst_and_reply_timeout(self):
        for timeout in (10.0, 0.02):
            self.now = 0.0
            with self.subTest(timeout=timeout), patch.object(
                flasher, "send_frame"
            ) as send, patch.object(
                flasher, "receive_reply", side_effect=self.no_reply
            ) as receive, self.assertRaisesRegex(
                flasher.ReplyTimeout, "No start-flash reply"
            ):
                flasher.start_flash(None, 3, 42, timeout)

            self.assertAlmostEqual(self.now, 1.1 + timeout)
            self.assertGreaterEqual(receive.call_count, 20)
            self.assertEqual(send.call_count, receive.call_count)
            self.assertEqual(receive.call_args_list[-1], call(
                None, 0xB10301, timeout
            ))
            for args in receive.call_args_list[:-1]:
                self.assertGreater(args.args[2], 0)
                self.assertLessEqual(args.args[2], min(timeout, 0.05))

    def test_start_flash_does_not_retry_other_errors(self):
        for result in (
            flasher.ToolError("CAN receive failed"),
            Mock(data=b""),
            Mock(data=struct.pack("<II", 4, 1)),
            Mock(data=struct.pack("<II", 3, 2)),
        ):
            with self.subTest(result=result), patch.object(
                flasher, "send_frame"
            ) as send, patch.object(
                flasher, "receive_reply", side_effect=[result]
            ), self.assertRaises(flasher.ToolError):
                flasher.start_flash(None, 3, 42, 1.0)

            self.assertEqual(send.call_count, 2)  # Reset and one start request.

    def test_flash_images_does_not_write_if_start_times_out(self):
        with patch.object(flasher, "load_image", return_value=b"firmware"), patch.object(
            flasher, "send_frame"
        ), patch.object(
            flasher, "receive_reply", side_effect=self.no_reply
        ), patch.object(flasher, "write_started_flash") as write:
            with self.assertRaises(flasher.ReplyTimeout):
                flasher.flash_images(None, 3, "bank_a.bin", "bank_b.bin", 42, 10.0)

        write.assert_not_called()

    def test_flash_images_continues_with_selected_bank_after_start_reply(self):
        reply = Mock(data=struct.pack("<II", 3, 1))
        with patch.object(
            flasher, "load_image", side_effect=[b"bank A", b"bank B"]
        ), patch.object(flasher, "send_frame"), patch.object(
            flasher, "receive_reply", return_value=reply
        ), patch.object(flasher, "write_started_flash") as write:
            flasher.flash_images(None, 3, "bank_a.bin", "bank_b.bin", 42, 10.0)

        write.assert_called_once_with(None, 3, b"bank B", 1, 10.0)

    def test_receive_reply_timeout_is_retryable(self):
        with patch.object(flasher.time, "monotonic", side_effect=[0.0, 1.0]):
            with self.assertRaises(flasher.ReplyTimeout):
                flasher.receive_reply(None, 0xB10301, 1.0)

    def test_version_required_for_both_flash_commands(self):
        parser = flasher.make_parser()
        for command in (
            ["start-flash", "--board-id", "3"],
            ["flash", "--board-id", "3", "--bank-a", "a", "--bank-b", "b"],
        ):
            with self.subTest(command=command), self.assertRaises(SystemExit):
                parser.parse_args(command)

    def test_version_is_a_32_bit_unsigned_integer(self):
        self.assertEqual(flasher.image_version_arg("0xFFFFFFFF"), 0xFFFFFFFF)
        for value in ("-1", "0x100000000", "invalid"):
            with self.subTest(value=value), self.assertRaises(
                argparse.ArgumentTypeError
            ):
                flasher.image_version_arg(value)


if __name__ == "__main__":
    unittest.main()

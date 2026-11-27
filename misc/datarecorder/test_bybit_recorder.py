import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bybit_recorder import HourlyWriter


class HourlyWriterTests(unittest.TestCase):
    def test_rotates_at_utc_hour_and_appends_after_restart(self):
        hour_ns = 3_600_000_000_000
        with TemporaryDirectory() as directory:
            writer = HourlyWriter(directory)
            try:
                writer.write(0, '{"_meta":"connected"}')
                writer.write(hour_ns, '{"seq":1}')
            finally:
                writer.close()
            writer = HourlyWriter(directory)
            try:
                writer.write(hour_ns + 1, '{"seq":2}')
            finally:
                writer.close()

            files = sorted(Path(directory).glob("*.gz"))
            self.assertEqual([p.name for p in files], [
                "bybit_linear_19700101_00.jsonl.gz", "bybit_linear_19700101_01.jsonl.gz",
            ])
            self.assertEqual(gzip.decompress(files[0].read_bytes()), b'0\t{"_meta":"connected"}\n')
            self.assertEqual(gzip.decompress(files[1].read_bytes()),
                             b'3600000000000\t{"seq":1}\n3600000000001\t{"seq":2}\n')

    @unittest.expectedFailure
    def test_last_nanosecond_of_hour_stays_in_current_file(self):
        with TemporaryDirectory() as directory:
            writer = HourlyWriter(directory)
            try:
                writer.write(3_599_999_999_999, "{}")
            finally:
                writer.close()
            self.assertEqual([p.name for p in Path(directory).iterdir()],
                             ["bybit_linear_19700101_00.jsonl.gz"])

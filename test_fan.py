import importlib.util
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'argv', ['server.py']), patch('threading.Thread.start'), patch('subprocess.run', side_effect=OSError):
    spec = importlib.util.spec_from_file_location('vitaldeck_server', pathlib.Path(__file__).with_name('server.py'))
    assert spec is not None and spec.loader is not None
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)


class FanTests(unittest.TestCase):
    def test_discovers_pwm_fan_without_fixed_hwmon_index(self):
        with tempfile.TemporaryDirectory() as root:
            fan = pathlib.Path(root, 'class/hwmon/hwmon7')
            fan.mkdir(parents=True)
            (fan / 'name').write_text('pwmfan\n')
            (fan / 'fan1_input').write_text('4407\n')
            (fan / 'pwm1').write_text('125\n')
            with patch.object(server, 'SYS', root):
                self.assertEqual(server.fan_stats(), {'rpm': 4407, 'power_pct': 49})


    def test_unavailable_and_stopped_fan_states(self):
        with tempfile.TemporaryDirectory() as root, patch.object(server, 'SYS', root):
            self.assertIsNone(server.fan_stats())
            fan = pathlib.Path(root, 'class/hwmon/hwmon3')
            fan.mkdir(parents=True)
            (fan / 'name').write_text('pwmfan')
            (fan / 'fan1_input').write_text('0')
            self.assertEqual(server.fan_stats(), {'rpm': 0, 'power_pct': None})
            (fan / 'pwm1').write_text('255')
            self.assertEqual(server.fan_stats(), {'rpm': 0, 'power_pct': 100})
            (fan / 'fan1_input').write_text('invalid')
            self.assertIsNone(server.fan_stats())
            (fan / 'name').write_text('unrelated_sensor')
            (fan / 'fan1_input').write_text('4000')
            self.assertIsNone(server.fan_stats())

    def test_snapshot_includes_fan(self):
        with patch('threading.Thread.start'), patch.object(server, 'docker_ps', return_value=None), patch.object(server, 'smart_data', return_value=None):
            sampler = server.Sampler()
        with patch.object(server, 'fan_stats', return_value={'rpm': 4407, 'power_pct': 49}), patch.object(sampler, '_check_alerts'):
            sampler._sample()
        self.assertEqual(sampler.get()['fan'], {'rpm': 4407, 'power_pct': 49})


if __name__ == '__main__':
    unittest.main()

import subprocess
import unittest
from unittest.mock import patch

from runner_processes import worker_active


class RunnerProcessTests(unittest.TestCase):
    def test_busy_runner_is_detected_with_pid_column(self):
        with patch('runner_processes.subprocess.run', return_value=subprocess.CompletedProcess([], 0,
                   'PID COMMAND\n123 Runner.Listener\n456 Runner.Worker\n', '')) as command:
            self.assertTrue(worker_active('runner'))
            self.assertEqual(command.call_args.args[0], ['docker', 'top', 'runner', '-eo', 'pid,comm'])

    def test_idle_listener_is_allowed(self):
        with patch('runner_processes.subprocess.run', return_value=subprocess.CompletedProcess([], 0,
                   'PID COMMAND\n123 docker-init\n456 Runner.Listener\n', '')):
            self.assertFalse(worker_active('runner'))

    def test_inspection_failure_cannot_be_mistaken_for_idle(self):
        with patch('runner_processes.subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'Docker top failed')):
            with self.assertRaisesRegex(RuntimeError, 'Cannot inspect'):
                worker_active('runner')

    def test_unexpected_listing_is_rejected(self):
        with patch('runner_processes.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'COMMAND\nRunner.Listener\n', '')):
            with self.assertRaisesRegex(RuntimeError, 'Unexpected'):
                worker_active('runner')

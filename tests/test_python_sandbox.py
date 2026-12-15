import unittest
from unittest.mock import patch

from nycti.python_sandbox import PythonSandboxError, run_python_sandbox


class PythonSandboxTests(unittest.TestCase):
    def test_allowed_programs_return_output(self) -> None:
        cases = (
            # name, code, timeout, expected output fragments
            ("print and result", "print('hello')\nresult = round(math.sqrt(81), 2)", 1, ("hello", "result = 9.0")),
            (
                "safe math imports",
                "import math as m\nfrom statistics import mean\nresult = (m.sqrt(81), mean([2, 4, 6]))",
                2,
                ("result = (9.0, 4)",),
            ),
            (
                "numpy",
                "import numpy as np\na = np.array([1, 2, 3, 4])\nresult = (float(np.mean(a)), np.cumsum(a).tolist())",
                3,
                ("result = (2.5, [1, 3, 6, 10])",),
            ),
            (
                "networkx",
                "import networkx as nx\ng = nx.Graph()\ng.add_edges_from([('a', 'b'), ('b', 'c')])\n"
                "result = nx.shortest_path(g, 'a', 'c')",
                3,
                ("result = ['a', 'b', 'c']",),
            ),
        )
        for name, code, timeout, expected in cases:
            with self.subTest(name):
                result = run_python_sandbox(code, timeout_seconds=timeout, max_output_chars=1000)
                for fragment in expected:
                    self.assertIn(fragment, result.output)

    def test_rejected_programs_raise(self) -> None:
        cases = (
            ("unsafe import", "import os", 1),
            ("file io", "open('/etc/passwd').read()", 1),
            ("numpy file io", "import numpy as np\nresult = np.load('/etc/passwd')", 2),
            ("timeout", "while True:\n    pass", 0.01),
        )
        for name, code, timeout in cases:
            with self.subTest(name), self.assertRaises(PythonSandboxError):
                run_python_sandbox(code, timeout_seconds=timeout, max_output_chars=1000)

    def test_run_python_sandbox_uses_isolated_interpreter(self) -> None:
        with patch("nycti.python_sandbox.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"ok": true, "output": "result = 4", "elapsed_ms": 1}'
            run.return_value.stderr = ""

            run_python_sandbox("result = 4", timeout_seconds=1, max_output_chars=1000)

        command = run.call_args.args[0]
        self.assertIn("-I", command)
        self.assertNotIn("-c", command)
        self.assertEqual("1", run.call_args.kwargs["env"]["OPENBLAS_NUM_THREADS"])


if __name__ == "__main__":
    unittest.main()

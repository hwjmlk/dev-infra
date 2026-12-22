from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from devinfra.envfile import Env, mask, parse_env_file, secret_descriptions


class EnvFileTest(unittest.TestCase):
    def _write(self, content: str) -> Path:
        tmp = Path(tempfile.mkdtemp())
        path = tmp / ".env"
        path.write_text(content, encoding="utf-8")
        return path

    def test_quotes_escapes_comments_and_multiline(self) -> None:
        path = self._write((
            'A="a\\"b"\n'
            'B="c\\\\d"\n'
            'C="e\\$F"\n'
            "D='x#y'\n"
            "E=plain # comment\n"
            "F=abc#def\n"
            "G=has=equals\n"
            "H=\n"
            "I=\"line1\nline2\"\n"
            "export J=bar\n"
            "K=\"${A}-x\"\n"
            "L='${A}'\n"
            "M=$A\n"
            "N=  spaced  \n"
        ))
        values, issues = parse_env_file(path, return_issues=True,
                                        process_values={})
        self.assertEqual(issues, [])
        self.assertEqual(values["A"], 'a"b')
        self.assertEqual(values["B"], "c\\d")
        self.assertEqual(values["C"], "e$F")
        self.assertEqual(values["D"], "x#y")
        self.assertEqual(values["E"], "plain")
        self.assertEqual(values["F"], "abc#def")
        self.assertEqual(values["G"], "has=equals")
        self.assertEqual(values["H"], "")
        self.assertEqual(values["I"], "line1\nline2")
        self.assertEqual(values["J"], "bar")
        self.assertEqual(values["K"], 'a"b-x')
        self.assertEqual(values["L"], "${A}")
        self.assertEqual(values["M"], 'a"b')
        self.assertEqual(values["N"], "spaced")

    def test_unclosed_quote_and_malformed_lines(self) -> None:
        path = self._write('A="unclosed\n')
        values, issues = parse_env_file(path, return_issues=True,
                                        process_values={})
        self.assertEqual(values["A"], "unclosed")
        self.assertEqual(len(issues), 1)
        self.assertIn("引号未闭合", issues[0])

        path = self._write("NOEQUALS\n1BAD=x\nB=ok\n")
        values, issues = parse_env_file(path, return_issues=True,
                                        process_values={})
        self.assertEqual(values, {"B": "ok"})
        self.assertEqual(len(issues), 2)

    def test_default_and_required_expansion(self) -> None:
        path = self._write((
            "A=${MISSING:-fallback}\n"
            "B=${A:+alt}\n"
            "C=${MISSING?boom}\n"
        ))
        values, issues = parse_env_file(path, return_issues=True,
                                        process_values={})
        self.assertEqual(values["A"], "fallback")
        self.assertEqual(values["B"], "alt")
        self.assertEqual(values["C"], "${MISSING?boom}")
        self.assertTrue(any("必需变量" in issue for issue in issues))

    def test_env_precedence_and_mask(self) -> None:
        path = self._write("A=file\nB=file\n")
        env = Env.load(path.parent, process_values={"A": "process"})
        self.assertEqual(env.get("A"), "process")
        self.assertEqual(env.source("A"), "进程环境")
        self.assertEqual(env.get("B"), "file")
        self.assertEqual(env.source("B"), ".env")
        self.assertEqual(env.source("C"), "默认值")
        self.assertEqual(mask(None), "")
        self.assertEqual(mask(""), '""')
        self.assertEqual(mask("secret"), "********")

    def test_secret_descriptions(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        (tmp / ".env.example").write_text(
            "# first line\n# second line\nKEY_ONE=change-me\n\n# desc two\nKEY_TWO=x\n",
            encoding="utf-8")
        desc = secret_descriptions(tmp)
        self.assertEqual(desc["KEY_ONE"], "first line；second line")
        self.assertEqual(desc["KEY_TWO"], "desc two")

    def test_utf8_bom_and_invalid_utf8(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        path = tmp / ".env"
        path.write_bytes("\ufeffA=1\n".encode("utf-8"))
        self.assertEqual(parse_env_file(path, process_values={}), {"A": "1"})
        path.write_bytes(b"A=\xff\xfe\n")
        values, issues = parse_env_file(path, return_issues=True,
                                        process_values={})
        self.assertEqual(values, {})
        self.assertTrue(issues)


if __name__ == "__main__":
    unittest.main()

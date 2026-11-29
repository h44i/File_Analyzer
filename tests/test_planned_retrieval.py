import json
import os
import subprocess
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError

from fastapi.testclient import TestClient

from codemap import qa
from codemap.app import create_app

PATH = "src/pipeline.py"
REPOSITORY = "codemap-fixture/planning"
GENERAL_QUESTION = "В какой последовательности работает программа?"


def git(directory, *arguments):
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", *arguments], cwd=directory, env=environment, capture_output=True, check=True).stdout


def make_checkout(directory):
    source = directory / PATH
    source.parent.mkdir(parents=True)
    source.write_text(
        "def load(path):\n    return open(path).read()\n\n\n"
        "def convert_option_value(raw):\n    return int(raw)\n",
        encoding="utf-8",
    )
    (directory / "src" / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(directory, "init", "--template=", "--initial-branch=main", "--object-format=sha1")
    git(directory, "-c", "core.autocrlf=false", "add", "--", "src")
    git(
        directory, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--no-gpg-sign", "-m", "planning fixture",
    )
    return git(directory, "rev-parse", "HEAD").decode("ascii").strip()


def completion(result):
    return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(result)}}]}).encode())


class PlannedRetrievalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(TemporaryDirectory(prefix="codemap-plan-")))
        cls.checkout = root / "repo"
        cls.sha = make_checkout(cls.checkout)

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "CODEMAP_LLM_API_KEY": "sk-test", "CODEMAP_LLM_BASE_URL": "https://api.example.test",
            "CODEMAP_LLM_MODEL": "", "CODEMAP_PORTABLE": "",
        }))
        database = Path(self.enterContext(TemporaryDirectory())) / "plan.sqlite3"
        self.client = self.enterContext(TestClient(create_app(database)))
        self.transport = self.enterContext(patch("codemap.qa.urlopen"))
        self.plan = {"keywords": [], "paths": [PATH]}
        self.calls = []
        with patch("codemap.repository.clone_repository", return_value=self.checkout):
            response = self.client.post("/import", data={"url": f"https://github.com/{REPOSITORY}"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)

    def use_model(self, plan=None):
        if plan is not None:
            self.plan = plan

        def reply(request, **_):
            body = json.loads(request.data)
            prompt = json.loads(body["messages"][-1]["content"])
            self.calls.append("plan" if "files" in prompt else "answer")
            if "files" in prompt:
                self.files_seen = prompt["files"]
                return completion(self.plan)
            chunk = prompt["chunks"][0]
            self.answered_from = [item["path"] for item in prompt["chunks"]]
            return completion({
                "answer": "Программа читает файл и переводит значение в целое число.",
                "citations": [{"chunk_id": chunk["id"], "start_line": chunk["start_line"], "end_line": chunk["start_line"]}],
            })

        self.transport.side_effect = reply

    def ask(self, question=GENERAL_QUESTION):
        return self.client.post("/question", json={"question": question, "repository": REPOSITORY, "sha": self.sha})

    def test_general_russian_question_is_answered_through_the_plan(self):
        self.use_model()
        response = self.ask()
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertIsNotNone(result["answer"])
        self.assertEqual(result["sources"][0]["path"], PATH)
        self.assertEqual(self.calls, ["plan", "answer"])
        self.assertIn(PATH, self.files_seen)

    def test_without_planning_the_same_question_finds_nothing(self):
        self.use_model()
        with patch.dict(os.environ, {"CODEMAP_LLM_API_KEY": ""}):
            response = self.ask()
        self.assertIsNone(response.json()["answer"])
        self.transport.assert_not_called()

    def test_plan_keywords_find_code_by_english_identifiers(self):
        self.use_model({"keywords": ["convert_option_value"], "paths": []})
        response = self.ask()
        self.assertIsNotNone(response.json()["answer"])
        self.assertIn(PATH, self.answered_from)

    def test_invented_paths_are_ignored(self):
        self.use_model({"keywords": [], "paths": ["no/such/file.py", "../../etc/passwd"]})
        response = self.ask()
        self.assertIsNone(response.json()["answer"])
        self.assertEqual(self.calls, ["plan"])

    def test_unusable_plan_does_not_break_a_normal_question(self):
        self.use_model()
        self.transport.side_effect = None
        replies = [completion({"unexpected": True}), completion({"unexpected": True})]
        self.transport.side_effect = lambda *_, **__: replies.pop(0) if replies else completion(
            {"answer": None, "citations": []},
        )
        response = self.ask("Где значение опции преобразуется: convert_option_value?")
        self.assertEqual(response.status_code, 200)

    def test_rejected_key_is_reported_with_a_clear_message(self):
        self.transport.side_effect = HTTPError("https://api.example.test", 401, "unauthorized", {}, None)
        response = self.ask("Что делает convert_option_value?")
        self.assertEqual(response.status_code, 503)
        self.assertIn("Ключ API не принят", response.json()["detail"])

    def test_plan_schema_rejects_extra_and_oversized_fields(self):
        with self.assertRaises(Exception):
            qa.ModelPlan.model_validate({"keywords": ["x"] * 9, "paths": []})
        with self.assertRaises(Exception):
            qa.ModelPlan.model_validate({"keywords": [], "paths": [], "extra": 1})


if __name__ == "__main__":
    unittest.main()

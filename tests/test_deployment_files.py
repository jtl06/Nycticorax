from pathlib import Path
import tomllib
import unittest


class DeploymentFileTests(unittest.TestCase):
    def test_docker_build_excludes_local_secrets_and_state(self) -> None:
        dockerignore = Path(".dockerignore").read_text(encoding="utf-8").splitlines()

        self.assertIn(".env", dockerignore)
        self.assertIn(".git", dockerignore)
        self.assertIn(".local", dockerignore)
        self.assertIn("benchmarks/results", dockerignore)
        self.assertIn(".venv", dockerignore)

    def test_container_runs_as_unprivileged_user(self) -> None:
        dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
        pyproject = Path("pyproject.toml").read_text(encoding="utf-8")

        self.assertIn("COPY benchmarks /app/benchmarks", dockerfile)
        fixtures = tomllib.loads(pyproject)["tool"]["setuptools"]["data-files"]["share/nycti/benchmarks"]
        self.assertLessEqual({"benchmarks/live_cases.json", "benchmarks/routing_cases.json"}, set(fixtures))
        self.assertIn("useradd --create-home --uid 10001 nycti", dockerfile)
        self.assertIn("\nUSER nycti\n", dockerfile)

    def test_compose_persists_sqlite_on_a_private_volume(self) -> None:
        compose = Path("docker-compose.yml").read_text(encoding="utf-8")

        self.assertNotIn("DATABASE_URL:", compose)  # Honor the URL in .env; never switch databases silently.
        self.assertIn("- nycti-data:/data", compose)
        self.assertNotIn("ports:", compose)
        dockerfile = Path("Dockerfile").read_text()
        self.assertIn("install -d -m 700 -o nycti -g nycti /data", dockerfile)
        self.assertIn("WORKDIR /data", dockerfile)
        self.assertIn("DATABASE_URL=sqlite+aiosqlite:///./nycti.db", Path(".env.example").read_text())
        self.assertIn("no-new-privileges:true", compose)


if __name__ == "__main__":
    unittest.main()

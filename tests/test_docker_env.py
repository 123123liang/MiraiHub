"""`scripts/docker_env.py` 回归：这个脚本决定「docker compose 能不能起来」。

2026-12-04 报障：`.env` 照抄 `.env.example`（开发默认值）后 `docker compose up`，
容器两秒即退，日志里只有

    RuntimeError: 启动策略校验失败 APP_ENV=prod：
      - JOIN_TICKET_SECRET 未配置或短于 32 字节
      - ADMIN_CORS_ORIGINS 生产禁止 *

所以这里锁三件事：
  1. 开发默认值必须被脚本判成「不合规」，且补出来的值能让 prod 断言通过；
  2. 已经合规的 `.env` 不能被脚本改一个字（幂等，避免每次部署都轮换密钥）；
  3. 补丁只动该动的行，其余行（上游地址 / 限流 / 出口池）原样保留。
"""
from __future__ import annotations

import importlib.util
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location("docker_env", ROOT / "scripts" / "docker_env.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


docker_env = _load_module()

#: `.env.example` 里与 prod 断言相关的原值（开发默认）。
DEV_DEFAULTS = {
    "ADMIN_CORS_ORIGINS": "*",
    "ADMIN_JWT_SECRET": "JWT_EXAMPLE_123456",
    "ADMIN_JWT_EXPIRE_HOURS": "24",
    "ADMIN_PASSWORD": "",
}

#: 已经合规的一套（等价于脚本上一次写入的结果）。
PROD_READY = {
    "ADMIN_CORS_ORIGINS": "http://127.0.0.1:8790,http://localhost:8790",
    "ADMIN_JWT_SECRET": "a" * 64,
    "JOIN_TICKET_SECRET": "b" * 64,
    "ADMIN_JWT_EXPIRE_HOURS": "8",
    "ADMIN_PASSWORD": "S3cure-Random-Passphrase",
}


class EnvAuditTests(unittest.TestCase):
    def test_dev_defaults_block_prod_boot(self):
        issues, fixes, _ = docker_env.audit(
            dict(DEV_DEFAULTS), domains=[], port=8790, force_secrets=False,
        )
        keys = {key for key, _ in issues}
        self.assertEqual(keys, {
            "ADMIN_JWT_SECRET", "JOIN_TICKET_SECRET", "ADMIN_PASSWORD",
            "ADMIN_CORS_ORIGINS", "ADMIN_JWT_EXPIRE_HOURS",
        })
        # 补出来的密钥必须真的够长（env_guard 要求 >=32 字节；64 位 hex 是 64 字符）。
        self.assertEqual(len(fixes["ADMIN_JWT_SECRET"]), 64)
        self.assertEqual(len(fixes["JOIN_TICKET_SECRET"]), 64)
        self.assertTrue(fixes["ADMIN_PASSWORD"])
        self.assertNotIn("*", str(fixes["ADMIN_CORS_ORIGINS"]))
        self.assertEqual(fixes["ADMIN_JWT_EXPIRE_HOURS"], "8")

    def test_fixed_values_pass_the_real_guard(self):
        """补完的值交给真正的 `env_guard.assert_boot_policy()` 判一遍。"""
        from admin import env_guard

        _, fixes, _ = docker_env.audit(
            dict(DEV_DEFAULTS), domains=[], port=8790, force_secrets=False,
        )
        merged = {**PROD_READY, **{k: v for k, v in fixes.items() if v is not None}}

        original_prod, original_settings = env_guard.IS_PROD, {
            "JWT_SECRET": env_guard.config.settings.JWT_SECRET,
            "JWT_EXPIRE_HOURS": env_guard.config.settings.JWT_EXPIRE_HOURS,
            "CORS_ORIGINS": env_guard.config.settings.CORS_ORIGINS,
            "ADMIN_PASSWORD": env_guard.config.settings.ADMIN_PASSWORD,
            "DEV_TOOLS": env_guard.config.settings.DEV_TOOLS,
            "ENABLE_DOCS": env_guard.config.settings.ENABLE_DOCS,
        }
        import os

        saved_env = {key: os.environ.get(key) for key in merged}
        try:
            env_guard.IS_PROD = True
            env_guard.config.settings.JWT_SECRET = merged["ADMIN_JWT_SECRET"]
            env_guard.config.settings.JWT_EXPIRE_HOURS = int(merged["ADMIN_JWT_EXPIRE_HOURS"])
            env_guard.config.settings.CORS_ORIGINS = merged["ADMIN_CORS_ORIGINS"].split(",")
            env_guard.config.settings.ADMIN_PASSWORD = merged["ADMIN_PASSWORD"]
            env_guard.config.settings.DEV_TOOLS = False
            env_guard.config.settings.ENABLE_DOCS = False
            for key in ("APP_ENV", "ADMIN_HOST", "ADMIN_DOCKER_PORTMAP_LOOPBACK",
                        "JOIN_TICKET_SECRET", "WORKBUDDY_DESKTOP", "WORKBUDDY_ANDROID"):
                os.environ.pop(key, None)
            os.environ["APP_ENV"] = "prod"
            os.environ["ADMIN_HOST"] = "0.0.0.0"
            os.environ["ADMIN_DOCKER_PORTMAP_LOOPBACK"] = "1"
            os.environ["JOIN_TICKET_SECRET"] = merged["JOIN_TICKET_SECRET"]
            env_guard.assert_boot_policy()  # 不抛异常 = 容器能起来
        finally:
            env_guard.IS_PROD = original_prod
            for key, value in original_settings.items():
                setattr(env_guard.config.settings, key, value)
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_prod_ready_env_has_no_issues(self):
        issues, fixes, _ = docker_env.audit(
            dict(PROD_READY), domains=[], port=8790, force_secrets=False,
        )
        self.assertEqual(issues, [])
        self.assertEqual(fixes, {})

    def test_domain_adds_https_and_http_origins(self):
        cors = docker_env.build_cors(["hub.example.com"], 8790)
        items = cors.split(",")
        self.assertIn("http://127.0.0.1:8790", items)
        self.assertIn("https://hub.example.com", items)
        self.assertIn("http://hub.example.com", items)
        self.assertNotIn("*", items)

    def test_domain_merges_without_dropping_existing_origins(self):
        env = {"ADMIN_CORS_ORIGINS": "https://old.example.com"}
        env.update({key: value for key, value in PROD_READY.items() if key != "ADMIN_CORS_ORIGINS"})
        issues, fixes, _ = docker_env.audit(
            env, domains=["new.example.com"], port=8790, force_secrets=False,
        )
        self.assertEqual([key for key, _ in issues], ["ADMIN_CORS_ORIGINS"])
        items = fixes["ADMIN_CORS_ORIGINS"].split(",")
        self.assertEqual(items[0], "https://old.example.com")  # 原有项不丢、顺序不变
        self.assertIn("https://new.example.com", items)

    def test_forbidden_client_flags_are_commented_out(self):
        env = dict(PROD_READY, WORKBUDDY_DESKTOP="1", ADMIN_DEV_TOOLS="1")
        issues, fixes, _ = docker_env.audit(env, domains=[], port=8790, force_secrets=False)
        keys = {key for key, _ in issues}
        self.assertIn("WORKBUDDY_DESKTOP", keys)
        self.assertIn("ADMIN_DEV_TOOLS", keys)
        self.assertIsNone(fixes["WORKBUDDY_DESKTOP"])
        self.assertEqual(fixes["ADMIN_DEV_TOOLS"], "0")

        lines = docker_env.apply_fixes(
            ["WORKBUDDY_DESKTOP=1", "ADMIN_DEV_TOOLS=1"], fixes,
        )
        self.assertTrue(all(
            line.lstrip().startswith("#") for line in lines if "WORKBUDDY_DESKTOP" in line
        ))
        self.assertIn("ADMIN_DEV_TOOLS=0", lines)


class EnvFileTests(unittest.TestCase):
    def _write(self, directory: str, name: str, text: str) -> pathlib.Path:
        path = pathlib.Path(directory) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_upsert_replaces_in_place_and_preserves_other_lines(self):
        lines = ["# 注释", "ADMIN_CORS_ORIGINS=*", "MARVIS_EGRESS_POOL=1,2,3"]
        out = docker_env.upsert(lines, "ADMIN_CORS_ORIGINS", "https://a.com")
        self.assertEqual(out[0], "# 注释")
        self.assertEqual(out[1], "ADMIN_CORS_ORIGINS=https://a.com")
        self.assertEqual(out[2], "MARVIS_EGRESS_POOL=1,2,3")
        self.assertEqual(len(out), len(lines))

        out = docker_env.upsert(out, "JOIN_TICKET_SECRET", "x" * 40)
        self.assertIn("JOIN_TICKET_SECRET=" + "x" * 40, out)
        self.assertIn("MARVIS_EGRESS_POOL=1,2,3", out)

    def test_write_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                tmp, ".env",
                "# 部署机：出口池\nMARVIS_EGRESS_POOL=1,2,3\n" + "\n".join(
                    f"{key}={value}" for key, value in DEV_DEFAULTS.items()
                ) + "\n",
            )
            self.assertEqual(docker_env.main(["--file", str(path), "--write"]), 0)
            first = path.read_text(encoding="utf-8")
            self.assertIn("MARVIS_EGRESS_POOL=1,2,3", first)

            code = docker_env.main(["--file", str(path), "--write", "--quiet"])
            self.assertEqual(code, 0)
            self.assertEqual(path.read_text(encoding="utf-8"), first)

    def test_backup_is_created_before_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, ".env", "ADMIN_CORS_ORIGINS=*\n")
            docker_env.main(["--file", str(path), "--write", "--quiet"])
            backups = list(pathlib.Path(tmp).glob(".env.bak-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "ADMIN_CORS_ORIGINS=*\n")

    def test_check_mode_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = self._write(tmp, "bad.env", "ADMIN_CORS_ORIGINS=*\n")
            self.assertEqual(docker_env.main(["--file", str(bad)]), 1)
            good = self._write(
                tmp, "good.env",
                "\n".join(f"{key}={value}" for key, value in PROD_READY.items()) + "\n",
            )
            self.assertEqual(docker_env.main(["--file", str(good), "--quiet"]), 0)


if __name__ == "__main__":
    unittest.main()

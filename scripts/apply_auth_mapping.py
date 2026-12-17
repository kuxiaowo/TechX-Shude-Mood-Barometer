"""Retired account-import command. Never open or mutate a legacy database."""


if __name__ == "__main__":
    raise SystemExit(
        "旧账号映射已停用。请为 MOOD_DB_PATH 配置空数据库，"
        "并通过 NetHub Accounts 登录建立成员。"
    )

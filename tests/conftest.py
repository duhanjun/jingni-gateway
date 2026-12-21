# -*- coding: utf-8 -*-
"""pytest 全局夹具：为离线 CI 提供确定性的鉴权测试密钥。

背景：T1 分级鉴权在未配置 ``JINGNI_READ_KEY`` 时返回 503（fail-closed），
而部分测试模块在 import 时即读取 ``config.API_KEY`` / ``config.TRADE_KEY``
构造请求头。CI 干净环境没有 ``.env``，没有任何密钥 -> 全部 503/401 失败。

本文件在测试模块 import 之前（pytest 先加载 conftest）注入短占位测试 key，
仅当环境未显式提供时生效（``setdefault``），不会覆盖真实环境变量。
值均为非敏感占位串，不是任何真实凭据。
"""

import os

# 占位测试密钥：仅用于离线单测；生产/真实环境通过环境变量注入真实 key。
TEST_READ_KEY = "test-read-key-not-a-real-secret-0123456789"
TEST_TRADE_KEY = "test-trade-key-not-a-real-secret-0123456789"

os.environ.setdefault("JINGNI_READ_KEY", TEST_READ_KEY)
os.environ.setdefault("JINGNI_TRADE_KEY", TEST_TRADE_KEY)

# -*- coding: utf-8 -*-
# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

import logging
import os
import time

from .utils.logging import setup_logger

# Fallback before we can safely read canonical constant definitions.
LOG_LEVEL_ENV = "COAPIS_LOG_LEVEL"

_bootstrap_err: Exception | None = None
try:
    # Load persisted env vars before importing modules that read env-backed
    # constants at import time (e.g., WORKING_DIR).
    from .envs import load_envs_into_environ

    load_envs_into_environ()
except Exception as exc:
    # Best effort: package import should not fail if env bootstrap fails.
    _bootstrap_err = exc

_t0 = time.perf_counter()
setup_logger(os.environ.get(LOG_LEVEL_ENV, "info"))
if _bootstrap_err is not None:
    logging.getLogger(__name__).warning(
        "coapis: failed to load persisted envs on init: %s",
        _bootstrap_err,
    )
try:
    from .compat.toolkit import install_toolkit_compat
    from .compat.agentscope_names import install_missing_message_names

    install_toolkit_compat()
    # 必须在任何 agentscope_runtime 适配器被导入之前补齐 v2 删掉的名字，
    # 否则 engine.runner.stream_query 会 ImportError，表现为聊天请求 0 输出。
    install_missing_message_names()
except Exception as exc:  # pragma: no cover - init must never die on compat
    logging.getLogger(__name__).warning(
        "coapis: toolkit compatibility install failed: %s",
        exc,
    )

logging.getLogger(__name__).debug(
    "%.3fs package init",
    time.perf_counter() - _t0,
)

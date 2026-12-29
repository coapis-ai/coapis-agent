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

"""Plan / SubTask 数据模型（B7 Stage2 阶段1 模型中立化，2026-12-25）。

从 ``compat/_v1_impl/v1_plan_model.py``（agentscope 1.x 内迁版）搬到中立处：
原生 Task 底座（``tasks_adapter``）、前端计划卡契约（``subtasks[].state``
等字段名）、runner 广播链都消费这套模型，不应再依赖 v1 隔离区。

字段形状与 1.x 内迁版**逐字一致**（历史会话里存过的计划状态必须还能读），
仅把 ``_get_timestamp`` 从 ``v1_utils`` 依赖改为本地中性实现。
``compat/_v1_impl/v1_plan_model.py`` 现仅从本模块 re-export，保证全链路
拿到的是同一批类对象（pydantic 类型身份不分裂）。
"""
import os
from datetime import datetime
from typing import Literal

import shortuuid
from pydantic import BaseModel, Field


def _get_timestamp(add_random_suffix: bool = False) -> str:
    """Get the current timestamp in the format YYYY-MM-DD HH:MM:SS.sss."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    if add_random_suffix:
        # Add a random suffix to the timestamp
        timestamp += f"_{os.urandom(3).hex()}"

    return timestamp


class SubTask(BaseModel):
    """The subtask model used in the plan module."""

    name: str = Field(
        description=(
            "The subtask name, should be concise, descriptive and not"
            "exceed 10 words."
        ),
    )
    description: str = Field(
        description=(
            "The subtask description, including the constraints, target and "
            "outcome to be achieved. The description should be clear, "
            "specific and concise, and all the constraints, target and "
            "outcome should be specific and measurable."
        ),
    )
    expected_outcome: str = Field(
        description=(
            "The expected outcome of the subtask, which should be specific, "
            "concrete and measurable."
        ),
    )
    outcome: str | None = Field(
        description="The actual outcome of the subtask.",
        default=None,
    )
    state: Literal["todo", "in_progress", "done", "abandoned"] = Field(
        description="The state of the subtask.",
        default="todo",
    )
    created_at: str = Field(
        description="The time the subtask was created.",
        default_factory=_get_timestamp,
    )
    # Result related fields
    finished_at: str | None = Field(
        description="The time the subtask was finished.",
        default=None,
    )

    def finish(self, outcome: str) -> None:
        """Finish the subtask with the actual outcome."""
        self.state = "done"
        self.outcome = outcome
        self.finished_at = _get_timestamp()

    def to_oneline_markdown(self) -> str:
        """Convert the subtask to MarkDown format."""
        status_map = {
            "todo": "- []",
            "in_progress": "- [][WIP]",
            "done": "- [x]",
            "abandoned": "- [][Abandoned]",
        }
        return f"{status_map[self.state]} {self.name}"

    def to_markdown(self, detailed: bool = False) -> str:
        """Convert the subtask to MarkDown format.

        Args:
            detailed (`bool`, defaults to `False`):
                Whether to include detailed information about the subtask.
        """
        status_map = {
            "todo": "- [ ] ",
            "in_progress": "- [ ] [WIP]",
            "done": "- [x] ",
            "abandoned": "- [ ] [Abandoned]",
        }

        if detailed:
            markdown_strs = [
                f"{status_map[self.state]}{self.name}",
                f"\t- Created At: {self.created_at}",
                f"\t- Description: {self.description}",
                f"\t- Expected Outcome: {self.expected_outcome}",
                f"\t- State: {self.state}",
            ]

            if self.state == "done":
                markdown_strs.extend(
                    [
                        f"\t- Finished At: {self.finished_at}",
                        f"\t- Actual Outcome: {self.outcome}",
                    ],
                )

            return "\n".join(markdown_strs)

        return f"{status_map[self.state]} {self.name}"


class Plan(BaseModel):
    """The plan model used in the plan module, contains a list of subtasks."""

    id: str = Field(default_factory=shortuuid.uuid)
    name: str = Field(
        description=(
            "The plan name, should be concise, descriptive and not exceed 10 "
            "words."
        ),
    )
    description: str = Field(
        description=(
            "The plan description, including the constraints, target and "
            "outcome to be achieved. The description should be clear, "
            "specific and concise, and all the constraints, target and "
            "outcome should be specific and measurable."
        ),
    )
    expected_outcome: str = Field(
        description=(
            "The expected outcome of the plan, which should be specific, "
            "concrete and measurable."
        ),
    )
    subtasks: list[SubTask] = Field(
        description=("A list of subtasks that make up the plan."),
    )
    created_at: str = Field(
        description="The time the plan was created.",
        default_factory=_get_timestamp,
    )
    state: Literal["todo", "in_progress", "done", "abandoned"] = Field(
        description="The state of the plan.",
        default="todo",
    )
    finished_at: str | None = Field(
        description="The time the plan was finished.",
        default=None,
    )
    outcome: str | None = Field(
        description="The actual outcome of the plan.",
        default=None,
    )

    def refresh_plan_state(self) -> str:
        """Refresh the plan state based on the states of its subtasks. This
        function only switches the plan state between "todo" and "in_progress".

        # TODO: Handle the plan state much more formally.
        """
        if self.state in ["done", "abandoned"]:
            return ""

        any_in_progress = any(_.state == "in_progress" for _ in self.subtasks)

        if any_in_progress and self.state == "todo":
            self.state = "in_progress"
            return "The plan state has been updated to 'in_progress'."

        elif not any_in_progress and self.state == "in_progress":
            self.state = "todo"
            return "The plan state has been updated to 'todo'."

        return ""

    def finish(
        self,
        state: Literal["done", "abandoned"],
        outcome: str,
    ) -> None:
        """Finish the plan."""
        self.state = state
        self.outcome = outcome
        self.finished_at = _get_timestamp()

    def to_markdown(self, detailed: bool = False) -> str:
        """Convert the plan to MarkDown format."""
        subtasks_markdown = "\n".join(
            [
                subtask.to_markdown(
                    detailed=detailed,
                )
                for subtask in self.subtasks
            ],
        )

        return "\n".join(
            [
                f"# {self.name}",
                f"**Description**: {self.description}",
                f"**Expected Outcome**: {self.expected_outcome}",
                f"**State**: {self.state}",
                f"**Created At**: {self.created_at}",
                "## Subtasks",
                subtasks_markdown,
            ],
        )
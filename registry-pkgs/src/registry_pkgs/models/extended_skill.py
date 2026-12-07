"""
Extended Skill Model for Registry-Specific Fields
"""

from datetime import UTC, datetime

from beanie import Insert, Replace, Save, SaveChanges, Update, before_event
from pydantic import Field

from ..database.guarded_write import GuardedDocumentMixin
from ._generated import Skill


class ExtendedSkill(GuardedDocumentMixin, Skill):
    """Extended Skill Document with Registry-Specific Fields"""

    tags: list[str] = Field(default_factory=list, description="Tags for categorization")
    enabled: bool = Field(default=True, description="Whether the skill is enabled")
    createdByRegistry: bool = Field(default=False, description="Whether Registry created and owns the skill")

    class Settings:
        name = "skills"
        keep_nulls = False
        use_state_management = True

    @before_event(Insert, Replace, Save, SaveChanges, Update)
    def update_timestamps(self) -> None:
        self.updatedAt = datetime.now(UTC)

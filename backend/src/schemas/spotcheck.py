from pydantic import BaseModel, ConfigDict, Field, model_validator


class SpotCheckCreate(BaseModel):
    """Open a closed-shift spot check over one signed run.

    ``first_sample_size`` is the first random batch per station.
    ``extra_quota`` is the remaining check budget shared after every first
    batch returns; ``total_quota`` is the same budget counted before the first
    draws and is converted to the remainder automatically.  Leave both empty to
    reserve exactly one slot per station that still has unchecked skates.
    """

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    run_id: int | None = Field(default=None, gt=0)
    first_sample_size: int = Field(default=1, ge=0, le=1000)
    extra_quota: int | None = Field(default=None, ge=0, le=5000)
    total_quota: int | None = Field(default=None, ge=0, le=5000)
    seed: int | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode='before')
    @classmethod
    def alias_names(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        aliases = {
            'first_sample_size': ('initial_sample_size', 'initial_sample', 'first_sample',
                                  'sample_size', 'first_batch_size', 'initial_batch_size'),
            'extra_quota': ('remaining_quota', 'additional_quota', 'remaining_slots',
                            'extra_slots', 'additional_slots'),
            'total_quota': ('total_slots', 'check_quota', 'quota', 'budget'),
            'run_id': ('analysis_run_id', 'run'),
        }
        for target, names in aliases.items():
            if target in data:
                continue
            for name in names:
                if name in data:
                    data[target] = data.pop(name)
                    break
        return data


class ReturnEntry(BaseModel):
    model_config = ConfigDict(extra='allow', str_strip_whitespace=True)
    ticket_id: str = Field(min_length=1, max_length=64)
    misrouted: bool

    @model_validator(mode='before')
    @classmethod
    def alias_names(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if 'ticket_id' not in data:
            for name in ('id', 'ticket', 'ticketId'):
                if name in data:
                    data['ticket_id'] = data.pop(name)
                    break
        if 'misrouted' not in data:
            for name in ('misdispatch', 'misroute', 'is_misrouted', 'wrong', 'is_wrong'):
                if name in data:
                    data['misrouted'] = data.pop(name)
                    return data
            if data.get('correct') is not None:
                data['misrouted'] = not bool(data['correct'])
        return data


class ReturnsSubmit(BaseModel):
    """Return slips for a check.

    Accepted shapes, freely combined:

    * ``{"returns": [{"ticket_id": "...", "misrouted": true}]}``
    * ``{"returns": {"SR-P01-01": true, "SR-P01-02": false}}``
    * ``{"misrouted": ["SR-P01-01"], "correct": ["SR-P01-02"]}``
    * ``{"first_returns": [...], "second_returns": [...]}`` to tag rounds
    * ``{"returns": [...], "round": 1}`` to force one round
    """

    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    returns: list[ReturnEntry] | dict[str, bool] = Field(default_factory=list)
    first_returns: list[ReturnEntry] | dict[str, bool] = Field(default_factory=list)
    second_returns: list[ReturnEntry] | dict[str, bool] = Field(default_factory=list)
    misrouted: list[str] = Field(default_factory=list)
    correct: list[str] = Field(default_factory=list)
    round: int | None = Field(default=None, ge=1, le=2)

    @model_validator(mode='before')
    @classmethod
    def alias_names(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        aliases = {
            'returns': ('records', 'slips', 'entries', 'results', 'return_slips'),
            'round': ('round_no', 'batch_round'),
        }
        for target, names in aliases.items():
            if target in data:
                continue
            for name in names:
                if name in data:
                    data[target] = data.pop(name)
                    break
        return data

    @model_validator(mode='after')
    def require_returns(self):
        if not self.returns and not self.first_returns and not self.second_returns \
                and not self.misrouted and not self.correct:
            raise ValueError('须至少提交一张回单。')
        return self

    def has_entries(self) -> bool:
        return bool(self.returns or self.first_returns or self.second_returns
                    or self.misrouted or self.correct)

    def rounds(self) -> list[tuple[int | None, object]]:
        """Yield ``(round, entries)`` pairs, one per tagged or untagged block."""

        blocks = []
        if self.returns:
            blocks.append((self.round, self.returns))
        if self.first_returns:
            blocks.append((1, self.first_returns))
        if self.second_returns:
            blocks.append((2, self.second_returns))
        if self.misrouted or self.correct:
            combined = {ticket: True for ticket in self.misrouted}
            for ticket in self.correct:
                combined.setdefault(ticket, False)
            blocks.append((self.round, combined))
        return blocks

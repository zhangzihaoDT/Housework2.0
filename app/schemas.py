from pydantic import BaseModel, Field


class FeishuChallenge(BaseModel):
    challenge: str
    token: str
    type: str


class FeishuMessageSender(BaseModel):
    sender_id: dict = {}
    sender_type: str = ""


class FeishuMessageBody(BaseModel):
    message_id: str = ""
    chat_id: str = ""
    chat_type: str = ""
    message_type: str = ""
    content: str = ""


class FeishuMessageEvent(BaseModel):
    sender: FeishuMessageSender = FeishuMessageSender()
    message: FeishuMessageBody = FeishuMessageBody()


class ChoreInput(BaseModel):
    message_id: str
    chat_id: str
    sender_open_id: str
    chore_text: str


class ParsedIncomingMessage(BaseModel):
    message_id: str
    chat_id: str
    sender_open_id: str
    raw_text: str
    receive_id_type: str = "chat_id"
    receive_id: str = ""


class ParsedChoreTask(BaseModel):
    task_type: str
    task_code: str = ""
    confidence: float = 1.0
    evidence: str = ""


class ClarificationRequest(BaseModel):
    quote: str = ""
    candidates: list[ParsedChoreTask] = Field(default_factory=list)
    reason: str = ""


class LLMParseResult(BaseModel):
    tasks: list[ParsedChoreTask] = Field(default_factory=list)
    ignored: list[str] = Field(default_factory=list)
    need_confirm: bool = False
    clarifications: list[ClarificationRequest] = Field(default_factory=list)
    raw_response: str | None = None
    failed: bool = False


class BookkeepingEvent(BaseModel):
    quote: str = ""
    actor: str = "none"
    completion: str = "none"
    decision: str = "ignore"
    direction: str = "unknown"
    amount: str | None = None
    item: str | None = None
    category: str | None = None
    occurred_date: str | None = None
    missing: list[str] = Field(default_factory=list)
    reason: str = ""
    confidence: float = 0.0


class BookkeepingParseResult(BaseModel):
    events: list[BookkeepingEvent] = Field(default_factory=list)
    raw_response: str | None = None
    failed: bool = False


class SettlementPeriodInfo(BaseModel):
    period_id: str
    period_start: str
    period_end: str


class MemberPoints(BaseModel):
    member_name: str
    points: int


class SettlementSummary(BaseModel):
    period_id: str
    period_start: str
    period_end: str
    summary: list[MemberPoints]
    total_points: int
    record_count: int

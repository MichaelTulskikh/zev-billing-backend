from pydantic import BaseModel

class SyncRequest(BaseModel):
    user_email: str
    calendar_id: str

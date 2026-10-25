"""Tokens de teste com sessao persistida, como os emitidos pelo login"""
import uuid
from datetime import datetime, timedelta, timezone

from app.auth.security import create_access_token, hash_token
from app.models.session import Session


async def token_com_sessao(session_factory, user_id) -> str:
    """Cria Session no banco do teste e devolve o JWT correspondente"""
    sid = uuid.uuid4()
    uid = uuid.UUID(str(user_id))
    token = create_access_token({"sub": str(uid), "sid": str(sid)})
    async with session_factory() as db:
        db.add(Session(
            id=sid,
            token_hash=hash_token(token),
            user_id=uid,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        await db.commit()
    return token

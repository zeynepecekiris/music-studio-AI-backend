"""
Push notifications through the Expo Push API.

Callers hand over a user id and a message kind; the text is picked per device
from the app language the device registered with. Sending happens on a
background thread so a slow push service never delays an API response.
"""
import logging
import threading
import time
from typing import Dict, List, Optional

import httpx

from db.base import SessionLocal
from db.models import PushToken

log = logging.getLogger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
RECEIPT_WAIT = 60        # seconds until Apple's answer is usually there
REPEAT_SECONDS = 3600    # like, unlike, like again: one push an hour is enough

# {name} = the other person's name, {text} = message preview
TEXTS: Dict[str, Dict[str, tuple]] = {
    "friend_request": {
        "tr": ("Yeni arkadaşlık isteği", "{name} seni arkadaş olarak eklemek istiyor"),
        "en": ("New friend request", "{name} wants to add you as a friend"),
        "de": ("Neue Freundschaftsanfrage", "{name} möchte dich als Freund hinzufügen"),
        "es": ("Nueva solicitud de amistad", "{name} quiere agregarte como amigo"),
        "fr": ("Nouvelle demande d'ami", "{name} veut t'ajouter en ami"),
        "it": ("Nuova richiesta di amicizia", "{name} vuole aggiungerti agli amici"),
        "ko": ("새 친구 요청", "{name}님이 친구 추가를 원해요"),
        "zh": ("新的好友请求", "{name} 想加你为好友"),
        "ar": ("طلب صداقة جديد", "{name} يريد إضافتك كصديق"),
    },
    "friend_accepted": {
        "tr": ("Artık arkadaşsınız", "{name} arkadaşlık isteğini kabul etti"),
        "en": ("You're friends now", "{name} accepted your friend request"),
        "de": ("Ihr seid jetzt Freunde", "{name} hat deine Anfrage angenommen"),
        "es": ("Ahora son amigos", "{name} aceptó tu solicitud de amistad"),
        "fr": ("Vous êtes amis", "{name} a accepté ta demande d'ami"),
        "it": ("Ora siete amici", "{name} ha accettato la tua richiesta"),
        "ko": ("이제 친구예요", "{name}님이 친구 요청을 수락했어요"),
        "zh": ("你们已成为好友", "{name} 接受了你的好友请求"),
        "ar": ("أصبحتما صديقين", "{name} قبل طلب صداقتك"),
    },
    "message": {
        "tr": ("{name}", "{text}"), "en": ("{name}", "{text}"), "de": ("{name}", "{text}"),
        "es": ("{name}", "{text}"), "fr": ("{name}", "{text}"), "it": ("{name}", "{text}"),
        "ko": ("{name}", "{text}"), "zh": ("{name}", "{text}"), "ar": ("{name}", "{text}"),
    },
    "song_message": {
        "tr": ("{name}", "Sana bir şarkı gönderdi 🎵"),
        "en": ("{name}", "Sent you a song 🎵"),
        "de": ("{name}", "Hat dir einen Song geschickt 🎵"),
        "es": ("{name}", "Te envió una canción 🎵"),
        "fr": ("{name}", "T'a envoyé une chanson 🎵"),
        "it": ("{name}", "Ti ha inviato una canzone 🎵"),
        "ko": ("{name}", "노래를 보냈어요 🎵"),
        "zh": ("{name}", "给你发了一首歌 🎵"),
        "ar": ("{name}", "أرسل لك أغنية 🎵"),
    },
    "shared_message": {
        "tr": ("{name}", "Sana bir gönderi iletti ✈️"),
        "en": ("{name}", "Sent you a post ✈️"),
        "de": ("{name}", "Hat dir einen Beitrag geschickt ✈️"),
        "es": ("{name}", "Te envió una publicación ✈️"),
        "fr": ("{name}", "T'a envoyé une publication ✈️"),
        "it": ("{name}", "Ti ha inviato un post ✈️"),
        "ko": ("{name}", "게시물을 보냈어요 ✈️"),
        "zh": ("{name}", "给你发了一条动态 ✈️"),
        "ar": ("{name}", "أرسل لك منشورًا ✈️"),
    },
    "feed_like": {
        "tr": ("{name}", "Paylaşımını beğendi ❤️"),
        "en": ("{name}", "Liked your post ❤️"),
        "de": ("{name}", "Gefällt dein Beitrag ❤️"),
        "es": ("{name}", "Le gustó tu publicación ❤️"),
        "fr": ("{name}", "A aimé ta publication ❤️"),
        "it": ("{name}", "Ha messo mi piace al tuo post ❤️"),
        "ko": ("{name}", "회원님의 게시물을 좋아해요 ❤️"),
        "zh": ("{name}", "赞了你的动态 ❤️"),
        "ar": ("{name}", "أعجب بمنشورك ❤️"),
    },
    "comment": {
        "tr": ("{name} yorum yaptı 💬", "{text}"),
        "en": ("{name} commented 💬", "{text}"),
        "de": ("{name} hat kommentiert 💬", "{text}"),
        "es": ("{name} comentó 💬", "{text}"),
        "fr": ("{name} a commenté 💬", "{text}"),
        "it": ("{name} ha commentato 💬", "{text}"),
        "ko": ("{name}님이 댓글을 남겼어요 💬", "{text}"),
        "zh": ("{name} 评论了 💬", "{text}"),
        "ar": ("{name} علّق 💬", "{text}"),
    },
    "song_like": {
        "tr": ("{name}", "Şarkını beğendi ❤️ {text}"),
        "en": ("{name}", "Liked your song ❤️ {text}"),
        "de": ("{name}", "Gefällt dein Song ❤️ {text}"),
        "es": ("{name}", "Le gustó tu canción ❤️ {text}"),
        "fr": ("{name}", "A aimé ta chanson ❤️ {text}"),
        "it": ("{name}", "Ha messo mi piace alla tua canzone ❤️ {text}"),
        "ko": ("{name}", "회원님의 노래를 좋아해요 ❤️ {text}"),
        "zh": ("{name}", "赞了你的歌曲 ❤️ {text}"),
        "ar": ("{name}", "أعجب بأغنيتك ❤️ {text}"),
    },
    "wall_post": {
        "tr": ("{name} duvarına yazdı ✍️", "{text}"),
        "en": ("{name} posted on your wall ✍️", "{text}"),
        "de": ("{name} hat auf deine Pinnwand geschrieben ✍️", "{text}"),
        "es": ("{name} escribió en tu muro ✍️", "{text}"),
        "fr": ("{name} a écrit sur ton mur ✍️", "{text}"),
        "it": ("{name} ha scritto sulla tua bacheca ✍️", "{text}"),
        "ko": ("{name}님이 담벼락에 글을 남겼어요 ✍️", "{text}"),
        "zh": ("{name} 在你的主页留言了 ✍️", "{text}"),
        "ar": ("{name} كتب على حائطك ✍️", "{text}"),
    },
    "mention": {
        "tr": ("{name} senden bahsetti", "{text}"),
        "en": ("{name} mentioned you", "{text}"),
        "de": ("{name} hat dich erwähnt", "{text}"),
        "es": ("{name} te mencionó", "{text}"),
        "fr": ("{name} t'a mentionné", "{text}"),
        "it": ("{name} ti ha menzionato", "{text}"),
        "ko": ("{name}님이 회원님을 언급했어요", "{text}"),
        "zh": ("{name} 提到了你", "{text}"),
        "ar": ("{name} أشار إليك", "{text}"),
    },
    "quote": {
        "tr": ("{name} seni alıntıladı 🔁", "{text}"),
        "en": ("{name} quoted you 🔁", "{text}"),
        "de": ("{name} hat dich zitiert 🔁", "{text}"),
        "es": ("{name} te citó 🔁", "{text}"),
        "fr": ("{name} t'a cité 🔁", "{text}"),
        "it": ("{name} ti ha citato 🔁", "{text}"),
        "ko": ("{name}님이 회원님을 인용했어요 🔁", "{text}"),
        "zh": ("{name} 引用了你 🔁", "{text}"),
        "ar": ("{name} اقتبس منك 🔁", "{text}"),
    },
}


# Custom sounds bundled in the app (assets/sounds, registered in app.config.js)
SOUNDS = {
    "friend_request": "friend.wav",
    "friend_accepted": "friend.wav",
    "message": "message.wav",
    "song_message": "message.wav",
    "shared_message": "message.wav",
    "feed_like": "friend.wav",
    "comment": "message.wav",
    "song_like": "friend.wav",
    "wall_post": "message.wav",
    "mention": "message.wav",
    "quote": "friend.wav",
}


def _display(user) -> str:
    return (getattr(user, "display_name", None) or getattr(user, "username", None) or "").strip()


def notify(db, user_id: str, kind: str, data: Optional[dict] = None, **fmt) -> None:
    """Queue a push of `kind` to every device of `user_id`. Never raises."""
    try:
        rows = db.query(PushToken).filter(PushToken.user_id == user_id).all()
        if not rows:
            return
        templates = TEXTS[kind]
        messages = []
        for r in rows:
            title, body = templates.get(r.language or "", templates["en"])
            messages.append({
                "to": r.token,
                "title": title.format(**fmt),
                "body": body.format(**fmt),
                "sound": SOUNDS.get(kind, "default"),
                "data": data or {},
            })
        threading.Thread(target=_send, args=(messages,), daemon=True).start()
    except Exception:
        log.exception("push: could not queue %s for %s", kind, user_id)


_recent: Dict[tuple, float] = {}


def notify_like(db, user_id: str, kind: str, data: dict, **fmt) -> None:
    """A like's push, but not again for the same like switched off and on."""
    now = time.time()
    for key in [k for k, at in list(_recent.items()) if now - at > REPEAT_SECONDS]:
        _recent.pop(key, None)
    key = (user_id, data.get("user_id"), data.get("target_type"), data.get("target_id"))
    if key in _recent:
        return
    _recent[key] = now
    notify(db, user_id, kind, data, **fmt)


def notify_new_message(db, conv, msg, sender) -> None:
    """
    Message push, always sent: the app itself hides it while that chat is on
    screen. An open socket doesn't prove that someone is looking; a phone that
    was locked or lost its connection can leave one behind for a while.
    """
    receiver_id = conv.user_b_id if conv.user_a_id == sender.id else conv.user_a_id
    data = {"type": "message", "conversation_id": conv.id, "user_id": sender.id}
    if msg.shared_type:
        notify(db, receiver_id, "shared_message", data, name=_display(sender))
    elif msg.content:
        text = msg.content if len(msg.content) <= 140 else msg.content[:137] + "..."
        notify(db, receiver_id, "message", data, name=_display(sender), text=text)
    else:
        notify(db, receiver_id, "song_message", data, name=_display(sender))


def _problem(answer: dict, token: str, dead: List[str]) -> None:
    """Log why a push failed. InvalidCredentials = no valid Apple push key on expo.dev."""
    err = (answer.get("details") or {}).get("error")
    log.warning("push: not delivered, %s (%s) for %s…", err, answer.get("message"), token[:24])
    if err == "DeviceNotRegistered":
        dead.append(token)


def _check_receipts(client, sent: Dict[str, str], dead: List[str]) -> None:
    """Expo accepting a push doesn't mean Apple did; that answer comes later."""
    time.sleep(RECEIPT_WAIT)
    ids = list(sent)
    res = client.post(EXPO_RECEIPTS_URL, json={"ids": ids}, headers={"Accept": "application/json"})
    for rid, receipt in ((res.json() or {}).get("data") or {}).items():
        if receipt.get("status") == "error":
            _problem(receipt, sent.get(rid, ""), dead)


def _send(messages: List[dict]) -> None:
    dead: List[str] = []
    sent: Dict[str, str] = {}  # receipt id -> token
    try:
        with httpx.Client(timeout=10) as client:
            for i in range(0, len(messages), 100):  # Expo accepts up to 100 per call
                chunk = messages[i:i + 100]
                res = client.post(EXPO_PUSH_URL, json=chunk, headers={"Accept": "application/json"})
                answer = res.json() or {}
                if answer.get("errors"):  # the whole request was refused
                    log.warning("push: refused: %s", answer["errors"])
                for msg, ticket in zip(chunk, answer.get("data") or []):
                    if ticket.get("status") == "error":
                        _problem(ticket, msg["to"], dead)
                    elif ticket.get("id"):
                        sent[ticket["id"]] = msg["to"]
            if sent:
                _check_receipts(client, sent, dead)
    except Exception:
        log.exception("push: send failed")
    if dead:
        db = SessionLocal()
        try:
            db.query(PushToken).filter(PushToken.token.in_(dead)).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

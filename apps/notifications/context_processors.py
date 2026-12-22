from .service import visible_notes


def notifications(request):
    if request.user.is_authenticated:
        count = visible_notes(request).filter(is_read=False).count()
        return {"unread_notifications": count}
    return {"unread_notifications": 0}

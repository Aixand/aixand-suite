"""Display titles for orchestration conversations and tasks."""


def display_title(*sources):
    for source in sources:
        for line in (source or "").splitlines():
            title = " ".join(line.split())
            if title:
                return title if len(title) <= 80 else title[:79].rstrip() + "…"
    return None


def delegated_title(task):
    return display_title(task.get("title"), task.get("instruction")) or "Delegated task"


def title_from_message(record, text):
    if not record.get("titlePending"):
        return False
    title = display_title(text)
    if title is None:
        return False
    record["title"] = title
    record.pop("titlePending")
    return True

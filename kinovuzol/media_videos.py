from django.utils.translation import gettext_lazy as _


VIDEO_TYPES = {
    "Trailer": _("Трейлер"),
    "Teaser": _("Тизер"),
    "Clip": _("Фрагмент"),
    "Behind the Scenes": _("За кадром"),
    "Featurette": _("Короткометражный материал"),
    "Bloopers": _("Неудачные дубли"),
    "Opening Credits": _("Вступительные титры"),
}


def gallery_videos(records, language, original_language):
    language = language.lower().split("-", 1)[0]

    def priority(video):
        preferred_language = video["language"] == language
        original = video["language"] == original_language
        official = video["official"]
        trailer = video["type"] == "Trailer"
        return (
            not (preferred_language and official and trailer),
            not (original and official and trailer),
            not preferred_language,
            not original,
            not official,
            not trailer,
        )

    videos = []
    for video in sorted(records or [], key=priority):
        site, key = video["site"], video["key"]
        if site == "YouTube":
            embed = f"https://www.youtube-nocookie.com/embed/{key}?autoplay=1"
            url = f"https://www.youtube.com/watch?v={key}"
            thumbnail = f"https://i.ytimg.com/vi/{key}/mqdefault.jpg"
        else:
            embed = f"https://player.vimeo.com/video/{key}?autoplay=1"
            url = f"https://vimeo.com/{key}"
            thumbnail = ""
        videos.append({
            "title": video["name"] or VIDEO_TYPES.get(video["type"], _("Ролик")),
            "type": VIDEO_TYPES.get(video["type"], _("Ролик")),
            "language": video["language"].upper(),
            "embed": embed,
            "url": url,
            "thumbnail": thumbnail,
        })
    return videos

from django import forms

from catalog.models import TorrentLink


class TorrentLinkForm(forms.ModelForm):
    suggestions = {
        "torrent-resolutions": ("2160p", "1080p", "1080i", "720p", "576p", "576i", "480p", "480i", "4320p"),
        "torrent-codecs": ("H.264 (AVC)", "H.265 (HEVC)", "AV1", "VP9", "MPEG-2", "VC-1", "MPEG-4 ASP"),
        "torrent-release-types": (
            "WEB-DL", "WEBRip", "BDRip", "BDRemux", "Blu-ray (BD25)", "Blu-ray (BD50)",
            "UHD Blu-ray", "UHD BDRemux", "HDTV", "HDTVRip", "DVD", "DVDRip",
        ),
    }

    class Meta:
        model = TorrentLink
        fields = ("page_url", "torrent_url", "magnet_url", "resolution", "codec", "release_type", "comment")
        widgets = {
            "resolution": forms.TextInput(attrs={"list": "torrent-resolutions"}),
            "codec": forms.TextInput(attrs={"list": "torrent-codecs"}),
            "release_type": forms.TextInput(attrs={"list": "torrent-release-types"}),
            "comment": forms.Textarea(attrs={"rows": 2, "class": "rounded-lg border border-edge bg-canvas px-3 py-2"}),
        }

"""Label used by the source directory and Telegram episode notifications."""
import re

from resources.lib.utils_theme import Colors


def source_label(addon, vid):
    title, size_tag, duration_tag = source_label_parts(addon, vid)
    return f'{size_tag}{duration_tag}{title}'.strip()


def source_label_parts(addon, vid):
    show_size = addon.getSettingBool("show_size")
    show_duration = addon.getSettingBool("show_duration_time")
    filter_enabled = addon.getSettingBool("filter_display_title_tmdb")
    color = Colors.LIMEGREEN if vid.get("provider") == "webshare.cz" else Colors.ORANGE

    size_tag = ""
    duration_tag = ""

    if show_size and vid.get("size_str"):
        raw = vid.get("size_str")
        try:
            from resources.lib.utils import convert_size_to_bytes, convert_size
            b = convert_size_to_bytes(raw)
        except Exception:
            b = None
        normalized = convert_size(b) if b else raw
        size_tag = f'[LIGHT][COLOR {color}][{normalized}][/LIGHT][/COLOR] '

    if show_duration and vid.get("duration_str") and vid["duration_str"] != "0":
        duration_tag = f'[LIGHT][COLOR gray][{vid["duration_str"]}][/COLOR][/LIGHT] '

    title = vid["title"]
    if filter_enabled:
        try:
            from resources.lib.utils_filter import clean_display_title
            title, _, _, _ = clean_display_title(
                vid["title"],
                explicit_tags=vid.get("tags", []),
                extension=vid.get("extension"),
                likes=vid.get("likes", 0)
            )
        except Exception:
            pass

    return title, size_tag, duration_tag


def source_list_labels(addon, video):
    title, size_tag, duration_tag = source_label_parts(addon, video)
    label = f'{size_tag}{duration_tag}{title}'.strip()
    attributes = ''
    attributes_on_second_row = addon.getSettingBool('poster_source_attributes_second_row')
    if attributes_on_second_row:
        size_tag = size_tag.replace(f'[COLOR {Colors.ORANGE}]', f'[COLOR {Colors.LIMEGREEN}]', 1)

    # Split the suffix emitted by clean_display_title, keeping episode markup.
    if attributes_on_second_row and addon.getSettingBool('filter_display_title_tmdb'):
        base, separator, suffix = title.rpartition(f'[COLOR {Colors.ORANGE}]   [ ')
        ending = ' ][/COLOR]'
        if separator and suffix.endswith(ending):
            title = base
            attributes = f'[COLOR {Colors.ORANGE}][ {suffix[:-len(ending)]} ][/COLOR]'
    if video.get('provider') == 'prehraj.to' and title.startswith('► '):
        title = f'[COLOR {Colors.ORANGE}]►[/COLOR]{title[1:]}'

    separator = f' [COLOR {Colors.ORANGE}]•[/COLOR] ' if attributes_on_second_row else ' • '
    details = separator.join(part for part in (
        (video.get('provider') or '').upper(), size_tag.strip(), duration_tag.strip(), attributes,
    ) if part)
    return label, title, details


def plain_source_label(addon, video):
    return re.sub(r'\[/?(?:COLOR(?: [^\]]+)?|LIGHT|B|I)\]', '', source_label(addon, video))

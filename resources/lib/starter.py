"""Open the PLAY.ER shortcuts declared in the STARTER settings category."""
from pathlib import Path
from xml.etree import ElementTree


def show_starter(addon):
    import xbmc
    import xbmcvfs
    from resources.lib.dialog_menu_xml import PlayErDialogMenuXML

    addon_path = addon.getAddonInfo('path')
    settings = Path(xbmcvfs.translatePath(addon_path)) / 'resources/settings.xml'
    root = ElementTree.parse(settings)
    buttons = root.findall("./section/category[@id='starter']/group/setting[@type='action']")
    actions = [
        {'label': addon.getLocalizedString(int(button.get('label'))),
         'action': 'run_builtin',
         'command': button.findtext('data')}
        for button in buttons if button.get('id') != 'starter_open'
    ]
    if not actions:
        return

    dialog = PlayErDialogMenuXML(
        'script-play_er-dialog_starter.xml', addon_path, 'Default', '1080i',
        actions=actions, dialog_title=addon.getLocalizedString(35701),
    )
    dialog.doModal()
    choice = dialog.selected_choice
    del dialog
    if 0 <= choice < len(actions):
        xbmc.executebuiltin(actions[choice]['command'])

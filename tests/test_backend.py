import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import tempfile
import time
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "global_menu_backend",
    ROOT / "global_menu_backend.py",
)
BACKEND = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BACKEND)


class BackendTests(unittest.TestCase):
    def test_safe_name_strips_control_chars(self):
        self.assertEqual(BACKEND.safe_name("<b>Firefox</b>\n"), "<b>Firefox</b>")

    def test_common_menus_follow_macos_order(self):
        menus = [
            {"label": "Help"},
            {"label": "History"},
            {"label": "Edit"},
            {"label": "Bookmarks"},
            {"label": "Window"},
            {"label": "File"},
            {"label": "View"},
        ]
        ordered = BACKEND.order_menus(menus)
        self.assertEqual(
            [item["label"] for item in ordered],
            ["File", "Edit", "View", "History", "Bookmarks", "Window", "Help"],
        )

    def test_unknown_menus_are_preserved_and_before_window(self):
        menus = [{"label": "Product"}, {"label": "File"}, {"label": "Window"}]
        ordered = BACKEND.order_menus(menus)
        self.assertEqual(
            [item["label"] for item in ordered],
            ["File", "Product", "Window"],
        )

    def test_app_name_prefers_class(self):
        window = {
            "class": "firefox",
            "initialClass": "Firefox",
            "title": "Mozilla Firefox",
        }
        name = BACKEND.app_name(window)
        self.assertEqual(name, "Firefox")

    def test_desktop_entry_prefers_main_app_over_url_handler(self):
        entry = BACKEND.desktop_entry_for({"class": "codium", "initialClass": "codium"})
        self.assertIsNotNone(entry)
        self.assertEqual(entry["name"], "VSCodium")
        self.assertEqual(entry["exec"][0], "/usr/bin/codium")
        self.assertTrue(any(action["name"] == "New Empty Window" for action in entry["actions"]))

    def test_desktop_exec_drops_field_codes(self):
        self.assertEqual(
            BACKEND.desktop_exec_argv("/usr/bin/codium --new-window %F %U"),
            ["/usr/bin/codium", "--new-window"],
        )
        self.assertEqual(BACKEND.desktop_exec_argv("firefox %u"), ["firefox"])

    def test_discover_menus_without_app_support_uses_standard_fallback(self):
        window = {
            "pid": 123,
            "class": "ghostty",
            "initialClass": "com.mitchellh.ghostty",
            "title": "Ghostty",
            "address": "0x1234",
        }
        with mock.patch.object(BACKEND, "apply_native_menubar_hide") as hide:
            menu = BACKEND.discover_menus(window)
            self.assertTrue(hide.called)
        self.assertEqual(menu["provider"], "fallback")
        self.assertEqual(menu["appName"], "Ghostty")
        self.assertEqual(
            [item["label"] for item in menu["menus"]],
            ["Ghostty", "File", "Edit", "View", "Window", "Help"],
        )
        app_menu = menu["menus"][0]
        self.assertEqual(app_menu["children"][0]["label"], "New Window")
        file_menu = menu["menus"][1]
        self.assertIn("Close Window", [item["label"] for item in file_menu["children"]])
        self.assertIn("Quit Application", [item["label"] for item in file_menu["children"]])

    def test_fallback_edit_shortcuts_use_terminal_modifiers(self):
        entry = BACKEND.desktop_entry_for({"class": "com.mitchellh.ghostty"})
        self.assertEqual(entry["name"], "Ghostty")
        menus = BACKEND.fallback_menus({
            "pid": 123,
            "class": "com.mitchellh.ghostty",
            "initialClass": "com.mitchellh.ghostty",
            "title": "Ghostty",
            "address": "0x1234",
        })
        edit = menus[2]
        copy = next(item for item in edit["children"] if item["label"] == "Copy")
        self.assertEqual(
            copy["path"][0]["action"]["lua"],
            'hl.dsp.send_shortcut({ mods = "CTRL SHIFT", key = "c" })',
        )

        browser_menus = BACKEND.fallback_menus({
            "pid": 123,
            "class": "firefox",
            "initialClass": "firefox",
            "title": "Firefox",
            "address": "0x5678",
        })
        browser_copy = next(
            item for item in browser_menus[2]["children"] if item["label"] == "Copy"
        )
        self.assertEqual(
            browser_copy["path"][0]["action"]["lua"],
            'hl.dsp.send_shortcut({ mods = "CTRL", key = "c" })',
        )

    def test_fallback_activate_runs_actions(self):
        path = [{
            "provider": "fallback",
            "action": {"kind": "exec", "argv": ["/usr/bin/true"]},
        }]
        with mock.patch("subprocess.Popen") as popen:
            self.assertTrue(BACKEND.fallback_activate(path))
            popen.assert_called_once()
            self.assertEqual(popen.call_args[0][0], ["/usr/bin/true"])

        hypr_path = [{
            "provider": "fallback",
            "action": {"kind": "hypr", "lua": 'hl.dsp.window.float({ action = "toggle" })'},
        }]
        with mock.patch("subprocess.run") as run:
            self.assertTrue(BACKEND.fallback_activate(hypr_path))
            run.assert_called_once()
            self.assertEqual(run.call_args[0][0][:2], ["hyprctl", "dispatch"])

        self.assertFalse(BACKEND.fallback_activate([{"provider": "fallback", "action": {"kind": "bad"}}]))

    def test_qt_popup_menu_roles_are_spliced_into_tree(self):
        class FakeAccessible:
            def __init__(self, role, name="", children=None):
                self.role = role
                self.name = name
                self.children = children or []

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                if 0 <= index < len(self.children):
                    return self.children[index]
                return None

            def get_state_set(self):
                return None

        leaf = FakeAccessible("menu item", "Open Device")
        popup = FakeAccessible("popup menu", "qv4l2", [leaf])
        file_item = FakeAccessible("menu item", "File", [popup])
        menu_bar = FakeAccessible("menu bar", "", [file_item])

        self.assertFalse(BACKEND.atspi_is_chromium_menu_bar(menu_bar))
        entries = BACKEND.atspi_menu_entries(menu_bar, [], 0, 123, False)
        self.assertEqual([entry["label"] for entry in entries], ["File"])
        self.assertEqual(
            [child["label"] for child in entries[0]["children"]],
            ["Open Device"],
        )
        self.assertEqual(
            BACKEND.atspi_step_children(file_item),
            [leaf],
        )

        # Chromium exposes a single lazy "More" item; a single-menu Qt app
        # still uses a popup menu child and must not be misdetected.
        chromium_bar = FakeAccessible("menu bar", "", [FakeAccessible("menu item", "More")])
        qt_single_bar = FakeAccessible(
            "menu bar", "", [FakeAccessible("menu item", "File", [popup])]
        )
        self.assertTrue(BACKEND.atspi_is_chromium_menu_bar(chromium_bar))
        self.assertFalse(BACKEND.atspi_is_chromium_menu_bar(qt_single_bar))

    def test_atspi_dynamic_activation_walks_lazy_submenus(self):
        activated = []

        class FakeNode:
            def __init__(self, role, name="", children=None, on_action=None):
                self.role = role
                self.name = name
                self.children = children or []
                self.on_action = on_action
                self.parent = None
                for child in self.children:
                    child.parent = self

            def add_child(self, child):
                child.parent = self
                self.children.append(child)

            def insert_after(self, anchor, child):
                index = self.children.index(anchor)
                child.parent = self
                self.children.insert(index + 1, child)

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                if 0 <= index < len(self.children):
                    return self.children[index]
                return None

            def get_index_in_parent(self):
                return self.parent.children.index(self) if self.parent else 0

            def get_n_actions(self):
                return 1

            def get_action_name(self, index):
                return "select"

            def do_action(self, index):
                if self.on_action:
                    self.on_action(self)

            def get_state_set(self):
                return None

            def get_attributes(self):
                return {}

        def add_submenu(container, item, submenu):
            container.insert_after(item, submenu)

        logical = FakeNode("menu", "More")
        view = FakeNode("menu item", "View", on_action=lambda item: (
            add_submenu(logical, item, FakeNode("menu", "More", [
                FakeNode("menu item", "Appearance", on_action=lambda appearance: (
                    add_submenu(appearance.parent, appearance, FakeNode("menu", "More", [
                        FakeNode("menu item", "Zen Mode", on_action=lambda leaf: activated.append(leaf.get_name())),
                    ]))
                )),
            ]))
        ))
        logical.add_child(view)
        more = FakeNode("menu item", "More", [logical])
        menu_bar = FakeNode("menu bar", "", [more])
        app = FakeNode("application", "demo", [menu_bar])

        steps = [
            {"role": "menu item", "label": "View", "occurrence": 0},
            {"role": "menu item", "label": "Appearance", "occurrence": 0},
            {"role": "menu item", "label": "Zen Mode", "occurrence": 0},
        ]
        with mock.patch.object(BACKEND, "atspi_prime_chromium", return_value=(menu_bar, logical)), \
             mock.patch.object(BACKEND.time, "sleep"):
            self.assertTrue(BACKEND.atspi_activate_dynamic(app, steps))
        self.assertEqual(activated, ["Zen Mode"])

    def test_autohide_native_menubar_via_show_menubar_action(self):
        def sample_menu(checked=True):
            return [{
                "label": "Settings",
                "children": [{
                    "label": "Show Menubar",
                    "checked": checked,
                    "enabled": True,
                    "path": [{
                        "provider": "atspi",
                        "pid": 42,
                        "dynamic": False,
                        "steps": [
                            {"role": "menu item", "label": "Settings", "occurrence": 0},
                            {"role": "menu item", "label": "Show Menubar", "occurrence": 0},
                        ],
                    }],
                    "children": [],
                }],
            }]

        old_done = BACKEND.native_menubar_autohide_done
        BACKEND.native_menubar_autohide_done = set()
        try:
            window = {"pid": 42, "address": "0x1", "class": "kdenlive"}
            menus = sample_menu(True)
            with mock.patch.object(BACKEND, "atspi_menubar_visible_height", return_value=30), \
                 mock.patch.object(BACKEND, "atspi_activate_static", return_value=True) as activate:
                self.assertTrue(BACKEND.maybe_autohide_native_menubar(window, object(), menus))
                self.assertFalse(menus[0]["children"][0]["checked"])
                self.assertEqual(activate.call_count, 1)
                # Only attempted once per window; a stale checkbox doesn't toggle twice.
                self.assertFalse(BACKEND.maybe_autohide_native_menubar(window, object(), sample_menu(True)))
                self.assertEqual(activate.call_count, 1)

            # CSS-collapsed GTK menu bars are skipped so menus stay accessible.
            collapsed = sample_menu(True)
            BACKEND.native_menubar_autohide_done = set()
            with mock.patch.object(BACKEND, "atspi_menubar_visible_height", return_value=1), \
                 mock.patch.object(BACKEND, "atspi_activate_static", return_value=True) as activate:
                self.assertFalse(BACKEND.maybe_autohide_native_menubar(window, object(), collapsed))
                self.assertTrue(collapsed[0]["children"][0]["checked"])
                self.assertEqual(activate.call_count, 0)
        finally:
            BACKEND.native_menubar_autohide_done = old_done

    def test_desktop_entry_matches_reverse_dns_window_class(self):
        entry = BACKEND.desktop_entry_for({
            "class": "org.localsend.localsend_app",
            "initialClass": "org.localsend.localsend_app",
        })
        self.assertIsNotNone(entry)
        self.assertEqual(entry["name"], "LocalSend")

    def test_split_label_accelerator(self):
        self.assertEqual(
            BACKEND.split_label_accelerator("Open File... Ctrl+O"),
            ("Open File...", "Ctrl+O"),
        )
        self.assertEqual(
            BACKEND.split_label_accelerator("Open Folder... Ctrl+K Ctrl+O"),
            ("Open Folder...", "Ctrl+K Ctrl+O"),
        )
        self.assertEqual(
            BACKEND.split_label_accelerator("Toggle Line Comment Ctrl+/"),
            ("Toggle Line Comment", "Ctrl+/"),
        )
        self.assertEqual(BACKEND.split_label_accelerator("Save All"), ("Save All", ""))

    def test_jsonc_set_top_level_preserves_comments_and_trailing_commas(self):
        text = '{\n  "workbench.colorTheme": "Omarchy",\n}'
        updated = BACKEND.jsonc_set_top_level(text, "window.menuBarVisibility", "hidden")
        self.assertIn('"workbench.colorTheme": "Omarchy",', updated)
        parsed = json.loads(updated)
        self.assertEqual(parsed["window.menuBarVisibility"], "hidden")

        commented = '{\n  // keep me\n  "a": 1\n}'
        updated2 = BACKEND.jsonc_set_top_level(commented, "b", True)
        self.assertIn("// keep me", updated2)
        self.assertTrue(json.loads(updated2.replace("// keep me", ""))["b"])

        updated3 = BACKEND.jsonc_set_top_level(updated2, "a", 2)
        self.assertEqual(
            json.loads(updated3.replace("// keep me", ""))["a"], 2
        )

    def test_gtk3_menubar_css_is_appended_once_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            css_dir = pathlib.Path(tmp) / "gtk-3.0"
            css_dir.mkdir()
            css_path = css_dir / "gtk.css"
            css_path.write_text(".my-widget { color: red; }\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                self.assertTrue(BACKEND.ensure_gtk3_menubar_css())
                content = css_path.read_text(encoding="utf-8")
                self.assertIn(".my-widget { color: red; }", content)
                self.assertIn(BACKEND.GTK3_MENUBAR_CSS_MARKER, content)
                self.assertEqual(content.count(BACKEND.GTK3_MENUBAR_CSS_MARKER), 1)
                self.assertFalse(BACKEND.ensure_gtk3_menubar_css())
                self.assertEqual(css_path.read_text(encoding="utf-8"), content)

    def test_ini_set_setting_preserves_other_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.ini")
            pathlib.Path(path).write_text(
                "[Settings]\ngtk-theme-name=Adwaita\n", encoding="utf-8"
            )
            changed = BACKEND.ini_set_setting(
                path, "Settings", "gtk-shell-shows-menubar", "1"
            )
            self.assertTrue(changed)
            content = pathlib.Path(path).read_text(encoding="utf-8")
            self.assertIn("gtk-theme-name=Adwaita", content)
            self.assertIn("gtk-shell-shows-menubar=1", content)
            self.assertFalse(
                BACKEND.ini_set_setting(path, "Settings", "gtk-shell-shows-menubar", "1")
            )

    def test_gtk_action_menus_built_from_generic_actions(self):
        window = {
            "class": "com.mitchellh.ghostty",
            "initialClass": "com.mitchellh.ghostty",
            "title": "Ghostty",
            "pid": 1,
            "address": "0x1",
        }
        actions = [
            {"name": "about", "enabled": True, "bus": "com.mitchellh.ghostty", "object_path": "/window/1"},
            {"name": "quit", "enabled": True, "bus": "com.mitchellh.ghostty", "object_path": "/app"},
            {"name": "new-tab", "enabled": True, "bus": "com.mitchellh.ghostty", "object_path": "/window/1"},
            {"name": "copy", "enabled": True, "bus": "com.mitchellh.ghostty", "object_path": "/window/1"},
            {"name": "paste", "enabled": True, "bus": "com.mitchellh.ghostty", "object_path": "/window/1"},
            {"name": "split-right", "enabled": True, "bus": "com.mitchellh.ghostty", "object_path": "/window/1"},
        ]
        menus = BACKEND.build_gtk_action_menus(window, actions)
        self.assertIsNotNone(menus)
        labels = [item["label"] for item in menus]
        self.assertEqual(labels[0], "Ghostty")
        self.assertIn("File", labels)
        self.assertIn("Edit", labels)
        self.assertIn("Window", labels)
        app_menu = menus[0]
        self.assertIn("About Ghostty", [item["label"] for item in app_menu["children"]])
        self.assertIn("Quit", [item["label"] for item in app_menu["children"]])
        edit = next(item for item in menus if item["label"] == "Edit")
        self.assertEqual([item["label"] for item in edit["children"]], ["Copy", "Paste"])
        self.assertEqual(edit["children"][0]["path"][0]["provider"], "gtkaction")
        self.assertEqual(edit["children"][0]["path"][0]["action"], "copy")

    def test_discover_menus_provider_order_and_auto_detection(self):
        window = {"pid": 1, "class": "demo", "initialClass": "demo", "address": "0x1", "title": "Demo"}
        fallback_result = [{"label": "File", "children": [{"label": "Quit", "path": []}]}]
        with mock.patch.object(BACKEND, "apply_native_menubar_hide"), \
             mock.patch.object(BACKEND, "should_hide_native_menubar", return_value=False):
            with mock.patch.object(BACKEND, "dbusmenu_menus", return_value=None), \
                 mock.patch.object(BACKEND, "atspi_menus", return_value=None), \
                 mock.patch.object(BACKEND, "canonical_menus", return_value=None), \
                 mock.patch.object(BACKEND, "gtk_actions_menus", return_value=fallback_result):
                menu = BACKEND.discover_menus(window)
                self.assertEqual(menu["provider"], "gtkaction")

            with mock.patch.object(BACKEND, "dbusmenu_menus", return_value=None), \
                 mock.patch.object(BACKEND, "atspi_menus", return_value=(None, fallback_result)), \
                 mock.patch.object(BACKEND, "gtk_actions_menus") as gtk:
                menu = BACKEND.discover_menus(window)
                self.assertEqual(menu["provider"], "atspi")
                self.assertFalse(gtk.called)

            with mock.patch.object(BACKEND, "dbusmenu_menus", return_value=fallback_result), \
                 mock.patch.object(BACKEND, "atspi_menus") as atspi:
                menu = BACKEND.discover_menus(window)
                self.assertEqual(menu["provider"], "dbusmenu")
                self.assertFalse(atspi.called)

    def test_apply_native_menubar_hide_updates_vscode_settings_and_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_dir = pathlib.Path(tmp) / ".config" / "VSCodium" / "User"
            settings_dir.mkdir(parents=True)
            settings = settings_dir / "settings.json"
            settings.write_text(
                '{\n  "workbench.colorTheme": "Omarchy",\n}', encoding="utf-8"
            )
            argv_dir = pathlib.Path(tmp) / ".vscode-oss"
            argv_dir.mkdir()
            argv = argv_dir / "argv.json"
            argv.write_text('{\n  "enable-crash-reporter": false\n}', encoding="utf-8")
            window = {"class": "codium", "initialClass": "codium", "pid": 1, "address": "0x1"}
            with mock.patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": os.path.join(tmp, ".config"), "HOME": tmp},
            ), mock.patch.object(
                BACKEND,
                "desktop_entry_for",
                return_value={"stem": "codium", "wm_class": ""},
            ):
                BACKEND.apply_native_menubar_hide(window, True)
                data = json.loads(settings.read_text(encoding="utf-8"))
                self.assertEqual(data["window.menuBarVisibility"], "hidden")
                self.assertEqual(data["editor.accessibilitySupport"], "on")
                argv_data = json.loads(argv.read_text(encoding="utf-8"))
                self.assertTrue(argv_data["force-renderer-accessibility"])
                gtk_ini = pathlib.Path(tmp) / ".config" / "gtk-3.0" / "settings.ini"
                self.assertIn("gtk-shell-shows-menubar=1", gtk_ini.read_text(encoding="utf-8"))


    def test_plugin_settings_opt_out_disables_automatic_writes_and_keyboard(self):
        with tempfile.TemporaryDirectory() as tmp:
            shell_config = pathlib.Path(tmp) / "omarchy" / "shell.json"
            shell_config.parent.mkdir(parents=True)
            shell_config.write_text(json.dumps({
                "bar": {"layout": {"left": [{
                    "id": BACKEND.PLUGIN_ID,
                    "manageNativeMenuBars": False,
                    "allowKeyboardFallback": False,
                }]}}
            }))
            settings = pathlib.Path(tmp) / "VSCodium" / "User" / "settings.json"
            settings.parent.mkdir(parents=True)
            settings.write_text("{}\n", encoding="utf-8")
            argv = pathlib.Path(tmp) / ".vscode-oss" / "argv.json"
            argv.parent.mkdir()
            argv.write_text("{}\n", encoding="utf-8")
            window = {
                "class": "codium",
                "initialClass": "codium",
                "pid": 1,
                "address": "0x1",
            }
            with mock.patch.dict(os.environ, {
                "XDG_CONFIG_HOME": tmp,
                "HOME": tmp,
            }), mock.patch.object(
                BACKEND,
                "desktop_entry_for",
                return_value={"stem": "codium", "wm_class": ""},
            ):
                self.assertFalse(BACKEND.manage_native_menu_bars_enabled())
                self.assertFalse(BACKEND.allow_keyboard_fallback_enabled())
                BACKEND.apply_native_menubar_hide(window, True)
                BACKEND.apply_startup_integration()
                self.assertEqual(settings.read_text(encoding="utf-8"), "{}\n")
                self.assertEqual(argv.read_text(encoding="utf-8"), "{}\n")
                with mock.patch.object(
                    BACKEND, "window_is_focused_pid", return_value=True
                ), mock.patch.object(BACKEND.subprocess, "run") as run:
                    self.assertFalse(
                        BACKEND.run_wtype(["-k", "Escape"], expected_pid=123)
                    )
                    run.assert_not_called()

                shell_config.write_text(json.dumps({
                    "bar": {"layout": {"left": [{
                        "id": BACKEND.PLUGIN_ID,
                        "manageNativeMenuBars": True,
                        "allowKeyboardFallback": True,
                    }]}}
                }))
                with mock.patch.object(
                    BACKEND, "window_is_focused_pid", return_value=False
                ), mock.patch.object(BACKEND.subprocess, "run") as run:
                    self.assertFalse(
                        BACKEND.run_wtype(["-k", "Escape"], expected_pid=123)
                    )
                    run.assert_not_called()
                with mock.patch.object(
                    BACKEND, "window_is_focused_pid", return_value=True
                ), mock.patch.object(BACKEND.subprocess, "run") as run:
                    self.assertTrue(
                        BACKEND.run_wtype(["-k", "Escape"], expected_pid=123)
                    )
                    run.assert_called_once()
                    self.assertEqual(
                        run.call_args[0][0], ["wtype", "-k", "Escape"]
                    )

    def test_config_writes_preserve_symlinks_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dotfiles = root / "dotfiles"
            dotfiles.mkdir()
            settings_target = dotfiles / "settings.json"
            settings_target.write_text('{\n  "theme": "Omarchy"\n}\n', encoding="utf-8")
            os.chmod(settings_target, 0o640)
            settings_link = root / "settings.json"
            settings_link.symlink_to(settings_target)
            self.assertTrue(
                BACKEND.jsonc_update_file(str(settings_link), "a", 1)
            )
            self.assertTrue(settings_link.is_symlink())
            self.assertEqual(
                json.loads(settings_target.read_text(encoding="utf-8"))["a"], 1
            )
            self.assertEqual(os.stat(settings_target).st_mode & 0o777, 0o640)

            ini_target = dotfiles / "settings.ini"
            ini_target.write_text("[Settings]\nfoo=bar\n", encoding="utf-8")
            ini_link = root / "settings.ini"
            ini_link.symlink_to(ini_target)
            self.assertTrue(
                BACKEND.ini_set_setting(
                    str(ini_link), "Settings", "baz", "qux"
                )
            )
            self.assertTrue(ini_link.is_symlink())
            self.assertIn(
                "baz=qux", ini_target.read_text(encoding="utf-8")
            )

            css_dir = root / "config" / "gtk-3.0"
            css_dir.mkdir(parents=True)
            css_target = dotfiles / "gtk.css"
            css_target.write_text("window { color: red; }\n", encoding="utf-8")
            css_link = css_dir / "gtk.css"
            css_link.symlink_to(css_target)
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "config")}):
                self.assertTrue(BACKEND.ensure_gtk3_menubar_css())
            self.assertTrue(css_link.is_symlink())
            content = css_target.read_text(encoding="utf-8")
            self.assertIn("window { color: red; }", content)
            self.assertIn(BACKEND.GTK3_MENUBAR_CSS_MARKER, content)

            outside = root / "other-user.json"
            outside.write_text("{}\n", encoding="utf-8")
            with mock.patch.object(BACKEND.os, "getuid", return_value=os.getuid() + 1):
                self.assertFalse(
                    BACKEND.jsonc_update_file(str(outside), "a", 1)
                )
            self.assertEqual(outside.read_text(encoding="utf-8"), "{}\n")

    def test_runtime_socket_hardening_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            socket_path = root / "test.sock"
            socket_path.write_text("regular file", encoding="utf-8")
            self.assertFalse(BACKEND.remove_stale_socket(str(socket_path)))
            self.assertTrue(socket_path.exists())
            socket_path.unlink()
            socket_path.symlink_to(root / "missing-target")
            self.assertFalse(BACKEND.remove_stale_socket(str(socket_path)))
            self.assertTrue(socket_path.is_symlink())
            socket_path.unlink()
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server.bind(str(socket_path))
                self.assertTrue(BACKEND.remove_stale_socket(str(socket_path)))
                self.assertFalse(socket_path.exists())
            finally:
                server.close()

            private_dir = root / "private"
            private_dir.mkdir(mode=0o700)
            os.chmod(private_dir, 0o700)
            self.assertTrue(BACKEND.is_owner_only_directory(str(private_dir)))
            os.chmod(private_dir, 0o755)
            self.assertFalse(BACKEND.is_owner_only_directory(str(private_dir)))

            first, second = socket.socketpair()
            try:
                uid = BACKEND.peer_uid(first)
                self.assertIn(uid, (None, os.getuid()))
            finally:
                first.close()
                second.close()

            closed = []

            class FakeConnection:
                def recv(self, _size):
                    return b"x" * (BACKEND.MAX_CLIENT_BUFFER + 16)

                def close(self):
                    closed.append(True)

            with mock.patch.object(BACKEND, "MAX_CLIENT_BUFFER", 32):
                BACKEND.handle_client(FakeConnection())
            self.assertEqual(closed, [True])

    def test_setup_preserves_restores_qt_env_and_cleans_without_jq(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            home.mkdir()
            state_home = root / "state"
            state_home.mkdir()
            runtime = root / "run"
            runtime.mkdir(mode=0o700)
            os.chmod(runtime, 0o700)
            plugin_dir = (
                home / ".config" / "omarchy" / "plugins" / BACKEND.PLUGIN_ID
            )
            (plugin_dir / "qtstyle").mkdir(parents=True)
            (plugin_dir / "global-menu-setup.sh").write_bytes(
                (ROOT / "global-menu-setup.sh").read_bytes()
            )
            os.chmod(plugin_dir / "global-menu-setup.sh", 0o755)
            (plugin_dir / "qtstyle" / "main.cpp").write_bytes(
                (ROOT / "qtstyle" / "main.cpp").read_bytes()
            )
            fake_bin = root / "bin"
            fake_bin.mkdir()
            hypr_log = root / "hypr.log"
            system_log = root / "system.log"
            scripts = {
                "hyprctl": '#!/bin/bash\nprintf "%s\\n" "$*" >> "$FAKE_HYPR_LOG"\n',
                "systemctl": (
                    '#!/bin/bash\nprintf "%s\\n" "$*" >> "$FAKE_SYSTEM_LOG"\n'
                    'if [[ "$*" == *"show-environment"* ]]; then\n'
                    "  printf 'QT_PLUGIN_PATH=/opt/user/qt/lib\\n"
                    "QT_STYLE_OVERRIDE=user-style\\n'\n"
                    "fi\nexit 0\n"
                ),
                "pkg-config": "#!/bin/bash\nexit 0\n",
                "moc": (
                    '#!/bin/bash\nout=""\nwhile (($#)); do\n'
                    '  if [[ $1 == -o ]]; then out=$2; shift 2; else shift; fi\n'
                    'done\n[[ -n $out ]] && mkdir -p "$(dirname "$out")" && : > "$out"\nexit 0\n'
                ),
                "g++": (
                    '#!/bin/bash\nout=""\nwhile (($#)); do\n'
                    '  if [[ $1 == -o ]]; then out=$2; shift 2; else shift; fi\n'
                    'done\n[[ -n $out ]] && mkdir -p "$(dirname "$out")" && : > "$out"\nexit 0\n'
                ),
                "omarchy": (
                    '#!/bin/bash\nif [[ "$1 $2" == "plugin list" ]]; then\n'
                    "  printf '[{\"id\":\"tenzin.omarchy-global-menu\",\"enabled\":false}]\\n'\n"
                    "fi\nexit 0\n"
                ),
                "jq": "#!/bin/bash\nexit 1\n",
                "sleep": "#!/bin/bash\nexit 0\n",
            }
            for name, content in scripts.items():
                path = fake_bin / name
                path.write_text(content, encoding="utf-8")
                os.chmod(path, 0o755)
            env = os.environ.copy()
            env.update({
                "HOME": str(home),
                "XDG_STATE_HOME": str(state_home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_RUNTIME_DIR": str(runtime),
                "PATH": str(fake_bin) + ":" + env.get("PATH", "/usr/bin:/bin"),
                "FAKE_HYPR_LOG": str(hypr_log),
                "FAKE_SYSTEM_LOG": str(system_log),
            })
            script = str(plugin_dir / "global-menu-setup.sh")
            subprocess.run(["bash", script, "--setup"], env=env, check=True)
            log_lines = hypr_log.read_text(encoding="utf-8").splitlines()
            plugin_qt = str(
                state_home / "omarchy" / "global-menu" / "qtstyle"
            )
            self.assertIn(f"setenv QT_PLUGIN_PATH {plugin_qt}", log_lines)
            self.assertIn("setenv QT_STYLE_OVERRIDE omarchyglobalmenu", log_lines)
            orig = (
                state_home / "omarchy" / "global-menu" / "qt-env-orig.json"
            )
            self.assertEqual(
                json.loads(orig.read_text(encoding="utf-8")),
                {
                    "QT_PLUGIN_PATH": "/opt/user/qt/lib",
                    "QT_STYLE_OVERRIDE": "user-style",
                },
            )
            env_conf = (
                home / ".config" / "environment.d" / "90-omarchy-global-menu.conf"
            )
            self.assertTrue(env_conf.exists())
            self.assertIn(
                "# >>> omarchy-global-menu >>>",
                (home / ".bashrc").read_text(encoding="utf-8"),
            )

            # cleanup-after-unload parses plugin state with python3, not jq.
            subprocess.run(
                ["bash", script, "--cleanup-after-unload"],
                env=env,
                check=True,
            )
            self.assertIn(
                "disable --now omarchy-global-menu.service",
                system_log.read_text(encoding="utf-8"),
            )
            self.assertFalse(env_conf.exists())
            self.assertNotIn(
                "omarchy-global-menu",
                (home / ".bashrc").read_text(encoding="utf-8"),
            )
            restored_lines = hypr_log.read_text(encoding="utf-8").splitlines()
            self.assertIn(
                "setenv QT_PLUGIN_PATH /opt/user/qt/lib", restored_lines
            )
            self.assertIn(
                "setenv QT_STYLE_OVERRIDE user-style", restored_lines
            )

            # Full cleanup removes saved environment originals and state.
            subprocess.run(["bash", script, "--uninstall"], env=env, check=True)
            self.assertFalse(
                (state_home / "omarchy" / "global-menu").exists()
            )

    def test_chromium_parse_menu_closes_opened_submenus_without_keyboard(self):
        class FakeNode:
            def __init__(self, role, name="", children=None, on_action=None, popup=False):
                self.role = role
                self.name = name
                self.children = children or []
                self.on_action = on_action
                self.popup = popup
                self.parent = None
                self.actions = 0
                for child in self.children:
                    child.parent = self

            def add_child(self, child):
                child.parent = self
                self.children.append(child)

            def insert_after(self, anchor, child):
                index = self.children.index(anchor)
                child.parent = self
                self.children.insert(index + 1, child)

            def remove_child(self, child):
                if child in self.children:
                    self.children.remove(child)

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                if 0 <= index < len(self.children):
                    return self.children[index]
                return None

            def get_index_in_parent(self):
                return self.parent.children.index(self) if self.parent else 0

            def get_n_actions(self):
                return 1

            def get_action_name(self, index):
                return "click"

            def do_action(self, index):
                self.actions += 1
                if self.on_action:
                    self.on_action(self)

            def get_state_set(self):
                return None

            def get_attributes(self):
                return {"haspopup": "menu"} if self.popup else {}

        root = FakeNode("menu", "More")
        opened = {}

        def toggle_view(item):
            sibling = opened.get("submenu")
            if sibling is None:
                sibling = FakeNode("menu", "More", [
                    FakeNode("menu item", "Zen Mode"),
                ])
                root.insert_after(item, sibling)
                opened["submenu"] = sibling
            else:
                root.remove_child(sibling)
                opened["submenu"] = None

        view = FakeNode("menu item", "View", on_action=toggle_view, popup=True)
        root.add_child(view)

        entries = BACKEND.atspi_chromium_parse_menu(root, [], 0, 123, time.monotonic() + 5)
        self.assertEqual([entry["label"] for entry in entries], ["View"])
        self.assertEqual(
            [entry["label"] for entry in entries[0]["children"]],
            ["Zen Mode"],
        )
        self.assertEqual(view.actions, 2)
        self.assertIsNone(BACKEND.atspi_submenu_sibling(root, view))

    def test_electron_button_menu_bar_detection_and_path_mode(self):
        class FakeNode:
            def __init__(self, role, name="", children=None, popup=False):
                self.role = role
                self.name = name
                self.children = children or []
                self.popup = popup

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                if 0 <= index < len(self.children):
                    return self.children[index]
                return None

            def get_state_set(self):
                return None

            def get_attributes(self):
                return {"haspopup": "menu"} if self.popup else {}

            def get_n_actions(self):
                return 1

            def get_action_name(self, index):
                return "open"

            def do_action(self, index):
                pass

        button_bar = FakeNode("menu bar", "", [
            FakeNode("button", "File", popup=True),
            FakeNode("button", "Edit", popup=True),
        ])
        item_bar = FakeNode("menu bar", "", [
            FakeNode("menu item", "File"),
        ])
        self.assertTrue(BACKEND.atspi_is_button_menu_bar(button_bar))
        self.assertFalse(BACKEND.atspi_is_button_menu_bar(item_bar))
        self.assertFalse(BACKEND.atspi_is_chromium_menu_bar(button_bar))
        path = BACKEND.atspi_path_entry(
            42, True, [{"role": "menu item", "label": "File", "occurrence": 0}],
            mode="electron_button_menus",
        )
        self.assertEqual(path[0]["mode"], "electron_button_menus")

    def test_atspi_menu_cache_avoids_repriming_dynamic_windows(self):
        old_cache = BACKEND.atspi_menu_cache
        BACKEND.atspi_menu_cache = {}
        window = {"pid": 42, "address": "0xcafe", "class": "codium"}
        cached_menus = [{"label": "File", "children": [{"label": "New"}]}]
        BACKEND.atspi_menu_cache[(42, "0xcafe")] = (
            0.0, cached_menus, True
        )
        try:
            with mock.patch.object(
                BACKEND, "atspi_app", return_value=(object(), object())
            ), mock.patch.object(
                BACKEND, "atspi_find_menu_bar",
                side_effect=AssertionError("must not probe menu bar"),
            ), mock.patch.object(
                BACKEND, "atspi_prime_chromium",
                side_effect=AssertionError("must not prime"),
            ):
                result = BACKEND.atspi_menus(window)
            self.assertIsNotNone(result)
            self.assertIs(result[1], cached_menus)
        finally:
            BACKEND.atspi_menu_cache = old_cache

    def test_failed_chromium_prime_is_backed_off_and_skipped_in_background(self):
        old_cache = BACKEND.atspi_menu_cache
        old_failures = BACKEND.chromium_prime_failures
        BACKEND.atspi_menu_cache = {}
        BACKEND.chromium_prime_failures = {}
        window = {"pid": 43, "address": "0xbeef", "class": "codium"}
        try:
            with mock.patch.object(
                BACKEND, "atspi_app", return_value=(object(), object())
            ), mock.patch.object(
                BACKEND, "load_web_menu_cache", return_value=None
            ), mock.patch.object(
                BACKEND, "load_dynamic_menu_cache", return_value=None
            ), mock.patch.object(
                BACKEND, "atspi_find_menu_bar", return_value=None
            ), mock.patch.object(
                BACKEND, "is_chromium_electron_process", return_value=True
            ), mock.patch.object(
                BACKEND, "atspi_prime_chromium", return_value=(None, None)
            ) as prime:
                self.assertIsNone(BACKEND.atspi_menus(window))
                self.assertEqual(prime.call_count, 1)
                # Cooldown suppresses a second prime during rapid events.
                self.assertIsNone(BACKEND.atspi_menus(window))
                self.assertEqual(prime.call_count, 1)

            BACKEND.chromium_prime_failures = {}
            with mock.patch.object(
                BACKEND, "atspi_app", return_value=(object(), object())
            ), mock.patch.object(
                BACKEND, "load_web_menu_cache", return_value=None
            ), mock.patch.object(
                BACKEND, "load_dynamic_menu_cache", return_value=None
            ), mock.patch.object(
                BACKEND, "atspi_find_menu_bar", return_value=None
            ), mock.patch.object(
                BACKEND, "is_chromium_electron_process", return_value=True
            ), mock.patch.object(
                BACKEND, "atspi_prime_chromium",
                side_effect=AssertionError("background must not prime"),
            ):
                self.assertIsNone(BACKEND.atspi_menus(window, allow_prime=False))
        finally:
            BACKEND.atspi_menu_cache = old_cache
            BACKEND.chromium_prime_failures = old_failures

    def test_web_menu_bar_discovery_only_inside_document_web(self):
        class FakeNode:
            def __init__(self, role, name="", children=None):
                self.role = role
                self.name = name
                self.children = children or []

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                if 0 <= index < len(self.children):
                    return self.children[index]
                return None

        web_bar = FakeNode("menu bar", "", [
            FakeNode("menu item", "File"),
            FakeNode("menu item", "Edit"),
        ])
        native_bar = FakeNode("menu bar", "", [
            FakeNode("menu item", "File"),
        ])
        document = FakeNode("document web", "Demo", [
            FakeNode("section", "", [web_bar]),
        ])
        app = FakeNode("application", "demo", [
            FakeNode("frame", "Demo", [
                native_bar,
                document,
            ]),
        ])
        old_web_bar = web_bar
        self.assertIs(BACKEND.atspi_find_web_menu_bar(app), old_web_bar)
        self.assertTrue(BACKEND.atspi_web_menu_bar_valid(web_bar))
        self.assertFalse(BACKEND.atspi_web_menu_bar_valid(
            FakeNode("menu bar", "", [FakeNode("button", "File")])
        ))

    def test_vscode_web_menu_persistent_cache_roundtrip_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "web-menus.json")
            window = {"pid": 1, "class": "codium", "initialClass": "codium"}
            menus = [{"label": "File", "children": [{"label": "New"}]}]
            with mock.patch.object(
                BACKEND, "WEB_MENU_CACHE_PATH", cache_path
            ), mock.patch.object(
                BACKEND, "vscode_app_version", return_value="1.2.3"
            ), mock.patch.object(
                BACKEND, "vscode_config_stamp",
                return_value={"settings_mtime": 100.0, "extensions_mtime": 200.0},
            ):
                BACKEND.store_web_menu_cache(window, menus)
                self.assertEqual(BACKEND.load_web_menu_cache(window), menus)
            with mock.patch.object(
                BACKEND, "WEB_MENU_CACHE_PATH", cache_path
            ), mock.patch.object(
                BACKEND, "vscode_app_version", return_value="2.0.0"
            ), mock.patch.object(
                BACKEND, "vscode_config_stamp",
                return_value={"settings_mtime": 100.0, "extensions_mtime": 200.0},
            ):
                self.assertIsNone(BACKEND.load_web_menu_cache(window))

    def test_dynamic_menu_persistent_cache_roundtrip_pid_rewrite_and_stamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = os.path.join(tmp, "dynamic-menus.json")
            window = {
                "pid": 7001,
                "address": "0x77",
                "class": "bitwarden",
                "initialClass": "bitwarden",
            }
            menus = [{
                "label": "File",
                "path": [{"provider": "atspi", "pid": 111, "dynamic": True, "steps": []}],
                "children": [{
                    "label": "New",
                    "path": [{
                        "provider": "atspi",
                        "pid": 222,
                        "dynamic": True,
                        "mode": "electron_button_menus",
                        "steps": [],
                    }],
                    "children": [],
                }],
            }]
            stamp = {"version": "1.0.0", "exe_mtime": 50.0, "exe_size": 1000}
            with mock.patch.object(
                BACKEND, "DYNAMIC_MENU_CACHE_PATH", cache_path
            ), mock.patch.object(
                BACKEND, "dynamic_menu_fingerprint", return_value=stamp
            ):
                BACKEND.store_dynamic_menu_cache(window, menus)
                loaded = BACKEND.load_dynamic_menu_cache(window)
                self.assertEqual(loaded, menus)
                BACKEND.rewrite_menu_path_pid(loaded, window["pid"])
                self.assertEqual(loaded[0]["path"][0]["pid"], 7001)
                self.assertEqual(
                    loaded[0]["children"][0]["path"][0]["pid"], 7001
                )
            with mock.patch.object(
                BACKEND, "DYNAMIC_MENU_CACHE_PATH", cache_path
            ), mock.patch.object(
                BACKEND, "dynamic_menu_fingerprint",
                return_value={"version": "2.0.0", "exe_mtime": 50.0, "exe_size": 1000},
            ):
                self.assertIsNone(BACKEND.load_dynamic_menu_cache(window))
            # Without a package version, the executable stamp invalidates it.
            stamp = {"version": "", "exe_mtime": 50.0, "exe_size": 1000}
            with mock.patch.object(
                BACKEND, "DYNAMIC_MENU_CACHE_PATH", cache_path
            ), mock.patch.object(
                BACKEND, "dynamic_menu_fingerprint", return_value=stamp
            ):
                BACKEND.store_dynamic_menu_cache(window, menus)
                self.assertEqual(BACKEND.load_dynamic_menu_cache(window), menus)
            with mock.patch.object(
                BACKEND, "DYNAMIC_MENU_CACHE_PATH", cache_path
            ), mock.patch.object(
                BACKEND, "dynamic_menu_fingerprint",
                return_value={"version": "", "exe_mtime": 51.0, "exe_size": 1000},
            ):
                self.assertIsNone(BACKEND.load_dynamic_menu_cache(window))

    def test_cached_web_menu_avoids_priming_and_rewrites_pid(self):
        old_cache = BACKEND.atspi_menu_cache
        BACKEND.atspi_menu_cache = {}
        window = {"pid": 8001, "address": "0x88", "class": "codium"}
        cached = [{
            "label": "File",
            "path": [{
                "provider": "atspi",
                "pid": 333,
                "dynamic": True,
                "mode": "web_dom_menubar",
                "steps": [],
            }],
            "children": [{
                "label": "New",
                "path": [{
                    "provider": "atspi",
                    "pid": 333,
                    "dynamic": True,
                    "mode": "web_dom_menubar",
                    "steps": [],
                }],
                "children": [],
            }],
        }]
        try:
            with mock.patch.object(
                BACKEND, "atspi_app", return_value=(object(), object())
            ), mock.patch.object(
                BACKEND, "atspi_find_menu_bar", return_value=None
            ), mock.patch.object(
                BACKEND, "is_chromium_electron_process", return_value=True
            ), mock.patch.object(
                BACKEND, "load_web_menu_cache", return_value=cached
            ), mock.patch.object(
                BACKEND, "atspi_prime_chromium",
                side_effect=AssertionError("must not prime when cached"),
            ):
                result = BACKEND.atspi_menus(window)
                self.assertEqual(result[1][0]["label"], "File")
                self.assertEqual(result[1][0]["path"][0]["pid"], 8001)
                self.assertEqual(
                    result[1][0]["children"][0]["path"][0]["pid"], 8001
                )
        finally:
            BACKEND.atspi_menu_cache = old_cache

    def test_visible_web_menu_bar_uses_cache_before_scraping(self):
        old_cache = BACKEND.atspi_menu_cache
        BACKEND.atspi_menu_cache = {}
        window = {"pid": 8002, "address": "0x99", "class": "codium"}
        cached = [{"label": "File", "children": [], "path": []}]
        try:
            with mock.patch.object(
                BACKEND, "atspi_app", return_value=(object(), object())
            ), mock.patch.object(
                BACKEND, "atspi_find_menu_bar", return_value=object()
            ), mock.patch.object(
                BACKEND, "atspi_menu_bar_in_web", return_value=True
            ), mock.patch.object(
                BACKEND, "atspi_is_button_menu_bar", return_value=False
            ), mock.patch.object(
                BACKEND, "atspi_is_chromium_menu_bar", return_value=False
            ), mock.patch.object(
                BACKEND, "load_web_menu_cache", return_value=cached
            ), mock.patch.object(
                BACKEND, "atspi_web_menus",
                side_effect=AssertionError("must not scrape when cached"),
            ):
                result = BACKEND.atspi_menus(window)
                self.assertEqual(result[1], cached)
        finally:
            BACKEND.atspi_menu_cache = old_cache

    def test_lazy_static_menu_populates_on_demand_and_dismisses(self):
        activated = []

        class FakeNode:
            def __init__(self, role, name="", children=None, on_action=None):
                self.role = role
                self.name = name
                self.children = list(children or [])
                self.on_action = on_action

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                if 0 <= index < len(self.children):
                    return self.children[index]
                return None

            def get_n_actions(self):
                return 1

            def get_action_name(self, index=0):
                return "click"

            def do_action(self, index=0):
                if self.on_action is not None:
                    self.on_action()

        def file_action():
            if not file_node.children:
                file_node.children.append(new_tab)

        def new_tab_action():
            activated.append("New Tab")

        new_tab = FakeNode(
            "menu item", "New Tab", on_action=new_tab_action
        )
        file_node = FakeNode(
            "menu", "File", on_action=file_action
        )
        menu_bar = FakeNode("menu bar", "Application", [file_node])
        app = FakeNode("application", "Firefox", [menu_bar])
        steps = [
            {"role": "menu", "label": "File", "occurrence": 0},
            {"role": "menu item", "label": "New Tab", "occurrence": 0},
        ]
        with mock.patch.object(
            BACKEND, "atspi_find_menu_bar", return_value=menu_bar
        ), mock.patch.object(BACKEND.time, "sleep"):
            self.assertTrue(BACKEND.atspi_activate_static(app, steps))
        self.assertEqual(activated, ["New Tab"])

    def test_lazy_static_menu_cache_skips_population_on_relaunch(self):
        old_cache = BACKEND.atspi_menu_cache
        BACKEND.atspi_menu_cache = {}
        window = {"pid": 9001, "address": "0xaa", "class": "firefox"}
        cached = [{
            "label": "File",
            "path": [{
                "provider": "atspi",
                "pid": 444,
                "dynamic": False,
                "steps": [{"role": "menu", "label": "File", "occurrence": 0}],
            }],
            "children": [{
                "label": "New Tab",
                "path": [{
                    "provider": "atspi",
                    "pid": 444,
                    "dynamic": False,
                    "steps": [
                        {"role": "menu", "label": "File", "occurrence": 0},
                        {"role": "menu item", "label": "New Tab", "occurrence": 0},
                    ],
                }],
                "children": [],
            }],
        }]
        try:
            with mock.patch.object(
                BACKEND, "atspi_app", return_value=(object(), object())
            ), mock.patch.object(
                BACKEND, "atspi_find_menu_bar", return_value=object()
            ), mock.patch.object(
                BACKEND, "atspi_menu_bar_in_web", return_value=False
            ), mock.patch.object(
                BACKEND, "atspi_is_button_menu_bar", return_value=False
            ), mock.patch.object(
                BACKEND, "atspi_is_chromium_menu_bar", return_value=False
            ), mock.patch.object(
                BACKEND, "load_dynamic_menu_cache", return_value=cached
            ), mock.patch.object(
                BACKEND, "atspi_populate_menu_bar",
                side_effect=AssertionError("must not open menus when cached"),
            ):
                result = BACKEND.atspi_menus(window)
                self.assertEqual(result[1][0]["label"], "File")
                self.assertEqual(result[1][0]["path"][0]["pid"], 9001)
                self.assertEqual(
                    result[1][0]["children"][0]["path"][0]["pid"], 9001
                )
        finally:
            BACKEND.atspi_menu_cache = old_cache

    def test_window_menu_cache_reuses_discovery_and_targeted_invalidation(self):
        old_window_cache = BACKEND.window_menu_cache
        old_dbus_cache = BACKEND.dbusmenu_cache
        old_actions_cache = BACKEND.desktop_actions_cache
        BACKEND.window_menu_cache = {}
        BACKEND.dbusmenu_cache = {}
        BACKEND.desktop_actions_cache = {}
        window = {"pid": 77, "address": "0x77", "class": "demo"}
        menu = {"type": "menu", "appName": "Demo", "provider": "fallback", "menus": []}
        try:
            with mock.patch.object(BACKEND, "discover_menus", return_value=menu) as discover:
                self.assertIs(BACKEND.build_menu_for_window(window), menu)
                self.assertIs(BACKEND.build_menu_for_window(window), menu)
                self.assertEqual(discover.call_count, 1)

            BACKEND.dbusmenu_cache[(77, "0x77")] = (time.monotonic(), None)
            BACKEND.desktop_actions_cache[(77, "0x77")] = (time.monotonic(), None)
            BACKEND.invalidate_caches_for_pid(77, "atspi")
            self.assertNotIn((77, "0x77"), BACKEND.window_menu_cache)
            self.assertIn((77, "0x77"), BACKEND.dbusmenu_cache)
            self.assertIn((77, "0x77"), BACKEND.desktop_actions_cache)
            BACKEND.invalidate_caches_for_pid(77, "gtkaction")
            self.assertNotIn((77, "0x77"), BACKEND.desktop_actions_cache)
            self.assertIn((77, "0x77"), BACKEND.dbusmenu_cache)
        finally:
            BACKEND.window_menu_cache = old_window_cache
            BACKEND.dbusmenu_cache = old_dbus_cache
            BACKEND.desktop_actions_cache = old_actions_cache


if __name__ == "__main__":
    unittest.main()

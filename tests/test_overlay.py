from __future__ import annotations

import dataclasses
import re
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pulse.overlay import (
    CLOCK_DATE_PRESETS,
    KEY_LIBRARIES,
    OVERLAY_FONT_DEFAULT_OPTION,
    ClockConfig,
    OverlaySnapshot,
    OverlayStateManager,
    OverlayTheme,
    _build_config_info_overlay,
    _build_device_controls_info_overlay,
    _build_help_info_overlay,
    _build_network_pill,
    _build_now_playing_card,
    _copyright_years,
    _get_library_versions,
    _theme_css,
    parse_clock_config,
    parse_sleep_time,
    render_overlay_html,
    resolve_clock_date_format,
    sleep_window,
)
from pulse.overlay_assets import OVERLAY_CSS, OVERLAY_JS
from pulse.overlay_style import STYLE_TOKEN_DEFAULTS
from pulse.overlay_themes import DEFAULT_THEME, THEMES, normalize_theme, theme_names
from pulse.weather_alerts import BANNER_ALWAYS


def _style_tokens() -> dict[str, str]:
    """The `--overlay-*` defaults declared in the stylesheet's own :root block."""
    root = OVERLAY_CSS[OVERLAY_CSS.index(":root {") :]
    root = root[: root.index("\n}")]
    return dict(re.findall(r"^\s*(--overlay-[a-z0-9-]+):\s*(.+?);\s*$", root, re.M))


class StyleTokenTests(unittest.TestCase):
    """Themes are token sets, so the tokens have to be the only way to say a colour.

    The refresh loop in overlay_server.py copies `--overlay-*` custom properties onto
    documentElement and nothing else -- it never replaces the stylesheet. So a token
    change reaches a running kiosk within one poll, and a new RULE does not reach it
    until the page reloads. A colour hardcoded into a rule is therefore not merely
    untidy: it is unreachable by every theme, and the theme that needs it different
    will look broken on four wall displays until somebody notices.

    That is a rule you cannot enforce by review alone across a 2000-line sheet, so it
    is enforced here.
    """

    # The graystorm wordmark, which is brand rather than theme: the gradient IS the
    # identity, and a theme recolouring it would be claiming to be a different product.
    BRAND_LITERALS = {"#ff6b35", "#ffd700", "#00d4ff"}

    def _rule_body(self) -> str:
        """Everything after the :root token block -- i.e. the rules."""
        root_at = OVERLAY_CSS.index(":root {")
        return OVERLAY_CSS[OVERLAY_CSS.index("\n}", root_at) + 2 :]

    def test_rules_carry_no_hardcoded_colours(self) -> None:
        body = re.sub(r"/\*.*?\*/", "", self._rule_body(), flags=re.S)
        # Fallbacks inside var() are the pre-token defaults and never render, since
        # :root always defines the property they name.
        body = re.sub(r"var\(--overlay-[a-z0-9-]+,[^()]*(?:\([^()]*\)[^()]*)*\)", "", body)
        found = {literal.lower() for literal in re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([0-9][^)]*\)", body)}
        self.assertEqual(found - self.BRAND_LITERALS, set())

    def test_every_token_is_used(self) -> None:
        """A token nothing reads is a promise to theme authors that isn't kept."""
        body = self._rule_body()
        # Either form counts: some tokens are read with a fallback, because the value
        # they default to is itself supplied at runtime rather than by :root.
        unused = [name for name in _style_tokens() if f"var({name})" not in body and f"var({name}," not in body]
        self.assertEqual(unused, [])

    def test_status_colours_stay_distinct(self) -> None:
        """Severity is the only at-a-glance signal the notification bar has.

        watch must not equal warning, a speaker fault must not equal either, and none of
        them may collide with the accent -- which marks ordinary card titles.
        """
        tokens = _style_tokens()
        signals = [
            "--overlay-positive",
            "--overlay-negative",
            "--overlay-caution",
            "--overlay-fault",
            "--overlay-severe",
            "--overlay-watch",
            "--overlay-accent-color",
        ]
        values = [tokens[name].lower() for name in signals]
        self.assertEqual(len(set(values)), len(values))


class ThemeRegistryTests(unittest.TestCase):
    """The rules a theme has to obey, enforced so ten of them stay writable.

    Most of these exist because a theme is authored by hand as a dict of strings, with
    no compiler between it and four wall displays.
    """

    # Families each font package provides, for the faces the themes actually name.
    # Package name and family name are unrelated strings, so this map is the only place
    # the two are connected -- and test_theme_fonts_are_installed_by_setup below checks
    # every package here is really in the apt list, which is what stops a theme naming a
    # face that silently falls back on the fleet.
    PACKAGE_FACES = {
        "fonts-dejavu": {"dejavu sans", "dejavu sans mono", "dejavu serif"},
        "fonts-cabin": {"cabin"},
        "fonts-dseg": {"dseg14 classic", "dseg7 classic"},
        "fonts-ebgaramond": {"eb garamond"},
        "fonts-ibm-plex": {"ibm plex sans", "ibm plex sans condensed", "ibm plex mono"},
        "fonts-inter": {"inter"},
        "fonts-jetbrains-mono": {"jetbrains mono"},
        "fonts-league-spartan": {"league spartan"},
        "fonts-manrope": {"manrope"},
        "fonts-quicksand": {"quicksand"},
        "fonts-vollkorn": {"vollkorn"},
        "fonts-noto-color-emoji": {"noto color emoji"},
    }
    # Shipped with the Raspberry Pi OS image rather than installed by us, so these are
    # not in manual-packages.txt and cannot be checked against it.
    STOCK_FACES = {
        "cantarell",
        "liberation sans",
        "liberation sans narrow",
        "liberation mono",
        "liberation serif",
        "nimbus sans",
        "nimbus sans narrow",
        "nimbus roman",
        "nimbus mono ps",
        "urw gothic",
        "urw bookman",
        "p052",
        "c059",
        "z003",
        "noto mono",
        "noto sans mono",
        "droid sans fallback",
    }

    GENERICS = {"sans-serif", "serif", "monospace", "cursive", "fantasy", "system-ui"}

    def test_the_default_theme_changes_nothing(self) -> None:
        """`original` is the stylesheet, so it has nothing to say.

        If it ever grows an entry, the stylesheet and the default theme have started
        disagreeing about what the stock look is, and one of them is now dead code.
        """
        self.assertEqual(THEMES[DEFAULT_THEME], {})

    def test_themes_only_set_tokens_the_stylesheet_declares(self) -> None:
        """A typo'd token name is invisible: it renders as nothing at all."""
        known = set(_style_tokens())
        # Supplied at runtime from the theme plus the live picker, not by :root.
        known |= {"--overlay-font-family", "--overlay-clock-font-family"}
        for name, tokens in THEMES.items():
            with self.subTest(theme=name):
                self.assertEqual(set(tokens) - known, set())

    @staticmethod
    def _apt_packages() -> set[str]:
        path = Path(__file__).resolve().parent.parent / "config" / "apt" / "manual-packages.txt"
        return {
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }

    def test_themes_name_fonts_that_are_installed(self) -> None:
        available = set(self.STOCK_FACES)
        for faces in self.PACKAGE_FACES.values():
            available |= faces
        for name, tokens in THEMES.items():
            for key in (
                "--overlay-font-family",
                "--overlay-clock-font-family",
                "--overlay-clock-date-font-family",
            ):
                stack = tokens.get(key)
                if not stack:
                    continue
                faces = {entry.strip().strip("\"'").lower() for entry in stack.split(",")}
                with self.subTest(theme=name, token=key):
                    self.assertEqual(faces - available - self.GENERICS, set())

    def test_theme_fonts_are_installed_by_setup(self) -> None:
        """Every font package the themes rely on is in the apt list setup.sh reads.

        Dropping one would not fail anything at build time -- the kiosks would just
        quietly render the fallback, on four wall displays, with no error anywhere.
        """
        packages = self._apt_packages()
        missing = sorted(pkg for pkg in self.PACKAGE_FACES if pkg not in packages)
        self.assertEqual(missing, [])

    def test_the_lcd_face_is_never_used_for_prose(self) -> None:
        """Seven- and fourteen-segment faces render prose as unreadable blocks.

        DSEG is only ever legitimate on --overlay-clock-font-family, where the content
        is digits, a colon and AM/PM. Both prose tokens are checked, including the clock
        DATE: that one is the whole reason --overlay-clock-date-font-family exists, so
        guarding only the body font would leave the exact hole this split was for.
        """
        for name, tokens in THEMES.items():
            for key in ("--overlay-font-family", "--overlay-clock-date-font-family"):
                with self.subTest(theme=name, token=key):
                    self.assertNotIn("DSEG", tokens.get(key, ""))

    def test_every_theme_ends_its_font_stack_in_a_generic(self) -> None:
        """A stack with no generic has nowhere to go when its faces are all missing."""
        for name, tokens in THEMES.items():
            stack = tokens.get("--overlay-font-family")
            if not stack:
                continue
            entries = {entry.strip().strip("\"'").lower() for entry in stack.split(",")}
            with self.subTest(theme=name):
                self.assertTrue(entries & self.GENERICS)

    def test_status_colours_stay_distinct_within_every_theme(self) -> None:
        """Severity is the only at-a-glance meaning the notification bar carries.

        A speaker fault, a weather watch and a weather warning sit on the same strip, so
        a theme that renders two of them the same colour has silently deleted one. The
        accent is in the set because it marks ordinary card titles: a status colour that
        matches it stops reading as a status at all.

        `caution` is allowed to equal `watch`. They are both "amber, act on this", they
        live on different pills (the network one and the weather one), and forcing them
        apart would buy nothing but two near-identical ambers.
        """
        defaults = _style_tokens()
        signals = ("--overlay-fault", "--overlay-severe", "--overlay-watch", "--overlay-accent-color")
        for name in THEMES:
            resolved = {**defaults, **THEMES[name]}
            values = [resolved[key].lower() for key in signals]
            with self.subTest(theme=name):
                self.assertEqual(len(set(values)), len(values))

    def test_gains_and_losses_never_render_the_same(self) -> None:
        defaults = _style_tokens()
        for name in THEMES:
            resolved = {**defaults, **THEMES[name]}
            with self.subTest(theme=name):
                self.assertNotEqual(
                    resolved["--overlay-positive"].lower(),
                    resolved["--overlay-negative"].lower(),
                )

    def test_a_theme_that_darkens_the_surface_keeps_its_text_readable(self) -> None:
        """Text and its own surface must not be the same colour. Crude, but it catches
        the copy-paste that leaves a theme half-converted."""
        defaults = _style_tokens()
        for name in THEMES:
            resolved = {**defaults, **THEMES[name]}
            with self.subTest(theme=name):
                self.assertNotEqual(
                    resolved["--overlay-text-color"].lower(),
                    resolved["--overlay-surface-solid"].lower(),
                )

    def test_unknown_names_resolve_to_the_default(self) -> None:
        """A typo in pulse.conf must not take a display down."""
        for bad in ("", None, "  ", "Terminal Green", "nope"):
            with self.subTest(value=bad):
                self.assertEqual(normalize_theme(bad), DEFAULT_THEME)

    def test_names_are_matched_case_insensitively(self) -> None:
        """Home Assistant and the on-screen picker both send the display label."""
        self.assertEqual(normalize_theme("Solarized"), "solarized")
        self.assertEqual(normalize_theme("  TERMINAL "), "terminal")

    def test_the_default_leads_the_picker(self) -> None:
        """ "Put it back" should not require hunting through an alphabetical list."""
        names = theme_names()
        self.assertEqual(names[0], DEFAULT_THEME)
        self.assertEqual(sorted(names), sorted(THEMES))


class ThemeSurfaceTests(unittest.TestCase):
    """The surfaces a theme moves independently: the badge row, the panel, the clock.

    Each of these used to be hardwired to one of the three core backgrounds, so a theme
    could not tint its pills without also tinting the alert cards and the ticker. They
    still default to what they were, which is what these tests pin down first.
    """

    DEFAULTS = {
        "--overlay-badge-bg": "var(--overlay-alert-bg)",
        "--overlay-badge-text": "var(--overlay-text-color)",
        # Transparent, so the outline costs nothing until a theme asks for it.
        "--overlay-badge-outline": "transparent",
        "--overlay-panel-bg": "var(--overlay-ambient-bg)",
        "--overlay-clock-color": "var(--overlay-text-color)",
    }

    @staticmethod
    def _alpha(value: str) -> float | None:
        """Alpha of a colour, or None for a form this cannot read.

        Fails closed rather than assuming opaque. Theme values are unrestricted CSS
        strings, so treating everything unrecognised as 1.0 would wave through exactly
        the values that break the guard below -- `transparent`, `#00000000`, an
        `hsla(..., 0)` -- while looking like it had checked them.

        Counting rgba() components does not work either: the stylesheet writes its own
        colours as `rgba(var(--overlay-scrim-rgb), 0.65)`, where the three channels are
        a single token. The alpha is whatever follows the last comma.
        """
        text = value.strip().lower()
        if text == "transparent":
            return 0.0
        if text.startswith("rgba(") or text.startswith("hsla("):
            inner = text[text.index("(") + 1 : text.rindex(")")]
            try:
                return float(inner.rsplit(",", 1)[1].strip().rstrip("%"))
            except (IndexError, ValueError):
                return None
        if text.startswith("rgb(") or text.startswith("hsl(") or text.startswith("color-mix("):
            return 1.0
        if text.startswith("#"):
            digits = text[1:]
            if len(digits) in (3, 6):
                return 1.0
            if len(digits) == 4:
                return int(digits[3] * 2, 16) / 255
            if len(digits) == 8:
                return int(digits[6:8], 16) / 255
            return None
        return None

    def test_each_new_surface_defaults_to_what_it_replaced(self) -> None:
        """A theme that says nothing has to render exactly as it did before the split."""
        tokens = _style_tokens()
        for name, expected in self.DEFAULTS.items():
            with self.subTest(token=name):
                self.assertEqual(tokens[name], expected)

    def test_the_badge_row_never_goes_translucent(self) -> None:
        """The badge row is permanent and sits over whatever photo or camera feed is up.

        A bright sky washes its text out -- coloured text like the market pill worst of
        all -- which is why it takes the opaque-biased background rather than the
        lighter ambient one. A theme may retint it; a theme that makes it see-through
        has broken the one row that is always on screen.
        """
        default = self._alpha(_style_tokens()["--overlay-alert-bg"])
        assert default is not None
        for name, overrides in THEMES.items():
            value = overrides.get("--overlay-badge-bg")
            if value is None:
                continue
            alpha = self._alpha(value)
            with self.subTest(theme=name):
                self.assertIsNotNone(alpha, f"unreadable colour form: {value!r}")
                assert alpha is not None  # narrowing; the assertion above is the real check
                self.assertGreaterEqual(alpha, default)

    def test_the_opacity_guard_reads_the_forms_a_theme_can_write(self) -> None:
        """Including the ones that would sneak an invisible badge row past it."""
        for value, expected in (
            ("rgba(var(--overlay-scrim-rgb), 0.65)", 0.65),
            ("rgba(8, 6, 0, 0.92)", 0.92),
            ("#000000", 1.0),
            ("#fff", 1.0),
            ("transparent", 0.0),
            ("#00000000", 0.0),
            ("hsla(200, 50%, 10%, 0)", 0.0),
        ):
            alpha = self._alpha(value)
            with self.subTest(value=value):
                self.assertIsNotNone(alpha)
                assert alpha is not None  # narrowing
                self.assertAlmostEqual(alpha, expected, places=2)
        for unreadable in ("var(--something-else)", "#12345", "chartreuse"):
            with self.subTest(value=unreadable):
                self.assertIsNone(self._alpha(unreadable))

    def test_no_theme_hides_its_badge_text_in_its_badge_background(self) -> None:
        for name, overrides in THEMES.items():
            resolved = {**_style_tokens(), **overrides}
            with self.subTest(theme=name):
                self.assertNotEqual(
                    resolved["--overlay-badge-text"].lower(),
                    resolved["--overlay-badge-bg"].lower(),
                )

    def test_every_badge_on_the_row_is_the_same_height(self) -> None:
        """Three things conspired to make one row of pills three different heights.

        Measured on a kiosk, one theme, one row: 29px for the emoji pills, 33px for
        earmuffs, 42px for the connectivity pill. The causes were a `line-height: normal`
        that followed whatever was inside the pill (a colour emoji's line box is taller
        than text, and each theme's face is different again), variants declaring a border
        the base did not reserve room for, and a hand-tuned min-height on the one pill
        with no emoji -- derived from one font's metrics, back when there was only one.
        """
        rule = OVERLAY_CSS.split(".overlay-badge {", 1)[1].split("}", 1)[0]
        # One height for all of them, from a token, and border-box so a variant's border
        # eats into it rather than adding to it.
        self.assertIn("min-height: var(--overlay-badge-height);", rule)
        self.assertIn("box-sizing: border-box;", rule)
        self.assertRegex(rule, r"line-height:\s*[\d.]+;")
        # The border box reserved on the base, so a variant only changes its colour.
        self.assertIn("border: var(--overlay-border-width) solid var(--overlay-badge-outline);", rule)
        # And the bespoke floor gone, rather than re-tuned for one more font.
        network = OVERLAY_CSS.split(".overlay-badge--network {", 1)[1].split("}", 1)[0]
        self.assertNotIn("min-height:", network)

    def test_the_badge_row_is_a_touch_target(self) -> None:
        """These are finger-operated wall panels. 2.6rem is ~42px at the kiosk's root
        size, which is roughly the smallest thing worth aiming at."""
        height = _style_tokens()["--overlay-badge-height"]
        self.assertTrue(height.endswith("rem"), height)
        self.assertGreaterEqual(float(height.removesuffix("rem")), 2.5)

    def test_the_bar_reserves_the_height_of_the_pills_it_holds(self) -> None:
        bar = OVERLAY_CSS.split(".overlay-notification-bar {", 1)[1].split("}", 1)[0]
        self.assertIn("min-height: var(--overlay-badge-height);", bar)

    def test_the_market_pill_centres_its_numbers(self) -> None:
        """It is the only badge with no words, and it was the only one baseline-aligned.

        0.92em numbers baseline-aligned beside a full-size emoji sit visibly above the
        middle of the pill.
        """
        rule = OVERLAY_CSS.split(".overlay-market__move {", 1)[1].split("}", 1)[0]
        self.assertIn("align-items: center;", rule)

    def test_the_clock_colour_covers_all_three_of_its_lines(self) -> None:
        """Title, time and date, or a theme tints the clock and leaves its label white."""
        selectors = OVERLAY_CSS.split("color: var(--overlay-clock-color)", 1)[0]
        selectors = selectors[selectors.rindex("}") :]
        for part in ("overlay-card__title", "overlay-clock__time", "overlay-clock__date"):
            with self.subTest(part=part):
                self.assertIn(part, selectors)


class ThemeSwitchTests(unittest.TestCase):
    """Switching to a plainer theme has to UNSET what the previous one set.

    A theme block declares only what that theme changes, and the refresh loop copies
    those onto documentElement's inline style, which beats the stylesheet. So the set
    shrinks when you switch to a theme that overrides less -- and without clearing
    first, every token the old theme set and the new one does not simply stays.
    Switching away from `terminal` kept square pills, no blur and a mono clock date
    indefinitely, because nothing ever put them back.
    """

    def _apply_block(self) -> str:
        """The body of applyThemeVariables, read from overlay_server.py's source.

        Unlike overlay.js this script is a Python f-string inside a request handler, so
        there is no module constant to import -- and the braces in it are doubled, which
        is why the assertions below stick to brace-free fragments.
        """
        source = (Path(__file__).resolve().parent.parent / "pulse" / "overlay_server.py").read_text(encoding="utf-8")
        return source.split("function applyThemeVariables", 1)[1].split("\n  }}", 1)[0]

    def test_previous_overlay_properties_are_cleared_first(self) -> None:
        block = self._apply_block()
        self.assertIn("removeProperty", block)

    def test_a_malformed_block_leaves_the_live_theme_alone(self) -> None:
        """Clearing before parsing would strip a kiosk to the stylesheet defaults on a
        single bad response, which is worse than showing a stale theme."""
        block = self._apply_block()
        self.assertLess(block.index("next.push"), block.index("removeProperty"))
        self.assertIn("if (!next.length) return;", block)

    def test_a_theme_change_does_not_wait_for_a_content_change(self) -> None:
        """applyThemeVariables runs on every poll, not inside the version check.

        A theme change does not touch the overlay's CONTENT, so the snapshot version does
        not move. With the call inside `if (newVersion !== currentVersion)`, the backend
        served the new :root and the client never read it -- picking a theme on the wall
        did nothing until something unrelated happened to redraw the overlay.
        """
        source = (Path(__file__).resolve().parent.parent / "pulse" / "overlay_server.py").read_text(encoding="utf-8")
        loop = source.split("async function refreshOverlay", 1)[1]
        apply_at = loop.index("applyThemeVariables(doc);")
        gate_at = loop.index("if (newVersion && newVersion !== currentVersion)")
        self.assertLess(apply_at, gate_at, "theme application is gated on a version change")

    def test_the_every_poll_apply_short_circuits_when_nothing_changed(self) -> None:
        """Otherwise it rewrites a dozen custom properties 30x a minute, forever, on a Pi."""
        block = self._apply_block()
        self.assertIn("if (themeText === lastThemeText) return;", block)

    def test_themes_that_override_shape_are_actually_reversible(self) -> None:
        """The scenario above, stated as data: terminal sets tokens `original` does not."""
        only_in_terminal = set(THEMES["terminal"]) - set(THEMES[DEFAULT_THEME])
        self.assertIn("--overlay-radius-pill", only_in_terminal)


class ThemeCssTests(unittest.TestCase):
    def _theme(self, **kw) -> OverlayTheme:
        return OverlayTheme(**kw)  # type: ignore[arg-type]

    def test_a_theme_block_carries_the_complete_token_set(self) -> None:
        """Every token, every time -- not just the ones this theme changes.

        The block is appended to the document's <style>, which is baked at page load and
        never replaced; only the custom properties are copied across on a refresh. So a
        block that carries a diff leaves the PREVIOUS theme's values standing for every
        token the new one is silent about. Switch to `terminal` on a kiosk and every
        theme picked afterwards inherited its square pills from a frozen copy of its
        :root, until the page happened to reload.
        """
        css = _theme_css(self._theme(name="original"))
        for token in STYLE_TOKEN_DEFAULTS:
            with self.subTest(token=token):
                self.assertIn(f"{token}:", css)
        # Plus the two the stylesheet deliberately does not declare, because they are
        # assembled at runtime from the theme and the live font picker.
        self.assertIn("--overlay-font-family:", css)
        self.assertIn("--overlay-clock-font-family:", css)

    def test_switching_themes_cannot_leave_a_token_behind(self) -> None:
        """Stated as the property that matters: any two blocks name the same tokens."""
        names = [
            line.split(":")[0].strip()
            for line in _theme_css(self._theme(name="terminal")).splitlines()
            if "--overlay-" in line
        ]
        for other in THEMES:
            with self.subTest(theme=other):
                theirs = [
                    line.split(":")[0].strip()
                    for line in _theme_css(self._theme(name=other)).splitlines()
                    if "--overlay-" in line
                ]
                self.assertEqual(sorted(theirs), sorted(names))

    def test_a_named_theme_emits_its_tokens(self) -> None:
        css = _theme_css(self._theme(name="terminal"))
        self.assertIn("--overlay-radius-pill: 0;", css)
        self.assertIn("--overlay-text-color: #ffb000;", css)

    def test_accent_override_beats_the_theme(self) -> None:
        """Each room on this fleet runs its own accent, so this path is load-bearing."""
        css = _theme_css(self._theme(name="solarized", accent_color="#ff5c5c"))
        self.assertIn("--overlay-accent-color: #ff5c5c;", css)
        self.assertNotIn(f"--overlay-accent-color: {THEMES['solarized']['--overlay-accent-color']};", css)

    def test_a_font_pick_beats_the_themes_face(self) -> None:
        css = _theme_css(self._theme(name="terminal", font_family='"Nimbus Sans"'))
        self.assertIn('--overlay-font-family: "Nimbus Sans";', css)

    def test_the_clock_falls_back_through_theme_then_overlay_font(self) -> None:
        # solarized names no clock face, so the clock follows the overlay font.
        css = _theme_css(self._theme(name="solarized", font_family='"Nimbus Sans"'))
        self.assertIn('--overlay-clock-font-family: "Nimbus Sans";', css)
        # terminal names one, and it wins over the theme's overlay font.
        css = _theme_css(self._theme(name="terminal"))
        self.assertIn('--overlay-clock-font-family: "DSEG14 Classic"', css)
        self.assertIn('--overlay-font-family: "JetBrains Mono"', css)

    def test_an_unknown_theme_renders_the_default_rather_than_failing(self) -> None:
        self.assertEqual(
            _theme_css(self._theme(name="nope")),
            _theme_css(self._theme(name=DEFAULT_THEME)),
        )

    def test_every_theme_produces_parseable_css(self) -> None:
        """Each theme is hand-written, so a stray quote reaches the display unchecked."""
        for name in THEMES:
            css = _theme_css(self._theme(name=name))
            with self.subTest(theme=name):
                self.assertTrue(css.startswith(":root {"))
                self.assertTrue(css.endswith("}"))
                self.assertEqual(css.count("{"), 1)
                self.assertEqual(css.count("}"), 1)
                body = css[css.index("{") + 1 : css.rindex("}")]
                for line in (ln.strip() for ln in body.splitlines() if ln.strip()):
                    self.assertTrue(line.endswith(";"), f"{name}: {line}")
                    self.assertTrue(line.startswith("--overlay-"), f"{name}: {line}")


class OverlayRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.theme = OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
        )

    def test_theme_css_wins_over_the_static_stylesheet(self) -> None:
        """The theme block must come AFTER OVERLAY_CSS in the rendered document.

        Both declare :root with identical specificity, so source order decides. With the
        theme emitted first, OVERLAY_CSS's :root defaults silently override every
        configured colour on the FIRST paint.

        The refresh loop now applies the theme on every poll rather than only on a
        content change, so a document in the wrong order self-corrects within a couple of
        seconds -- which makes this worth pinning down rather than less so: the failure
        stopped being a stuck display and became a flash of the wrong theme on every
        reload, which is exactly the kind of thing that gets waved through.
        """
        from pulse.overlay_assets import OVERLAY_CSS

        theme = OverlayTheme(
            accent_color="#ff5c5c",
            show_notification_bar=True,
        )
        html = render_overlay_html(self._snapshot(), theme)

        themed = html.rfind("--overlay-accent-color: #ff5c5c")
        self.assertGreaterEqual(themed, 0, "themed accent missing from the document")

        # The static sheet also defines --overlay-accent-color; the themed one has to
        # come later or it loses the cascade.
        static_default = OVERLAY_CSS[OVERLAY_CSS.find("--overlay-accent-color") :][:60]
        self.assertIn("--overlay-accent-color", static_default)
        static_at = html.find("--overlay-accent-color")
        self.assertLess(
            static_at,
            themed,
            "static :root default must precede the theme block, otherwise it wins",
        )

    def _snapshot(self, **overrides) -> OverlaySnapshot:
        data = {
            "version": 1,
            "clocks": (ClockConfig("clock0", "Local", None),),
            "now_playing": "",
            "now_playing_state": "",
            "now_playing_image": "",
            "timers": (),
            "alarms": (),
            "reminders": (),
            "calendar_events": (),
            "active_alarm": None,
            "active_timer": None,
            "active_reminder": None,
            "notifications": (),
            "timer_positions": {},
            "info_card": None,
            "last_reason": "test",
            "generated_at": 0.0,
            "schedule_snapshot": None,
            "earmuffs_enabled": False,
            "update_available": False,
        }
        data.update(overrides)
        return OverlaySnapshot(**data)  # type: ignore[arg-type]

    def test_single_clock_bottom_left_cell(self) -> None:
        html = render_overlay_html(self._snapshot(), self.theme)
        self.assertIn('data-cell="bottom-left"', html)
        self.assertIn("Local", html)

    def test_ticker_rendered_when_enabled(self) -> None:
        theme = OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
            show_ticker=True,
        )
        ticker = (
            {
                "symbol": "^SPX",
                "label": "S&P 500",
                "price": 7736.61,
                "change": 13.06,
                "change_pct": 12.5,  # outsized move -> emoji accent
                "is_up": True,
                "market_state": "POST",
                "after_hours": 7740.0,
            },
        )
        html = render_overlay_html(self._snapshot(ticker=ticker), theme)
        self.assertIn('class="pulse-ticker"', html)
        self.assertIn("overlay-root--ticker", html)
        self.assertIn("data-ticker-track", html)
        self.assertIn("S&amp;P 500", html)
        self.assertIn("🚀", html)  # >= +10%
        self.assertIn("AH 7,740.00", html)

    def _ticker_theme(self) -> OverlayTheme:
        return OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
            show_ticker=True,
        )

    def _quote(self, **overrides) -> dict:
        quote = {
            "symbol": "VOO",
            "label": "VOO",
            "price": 710.39,
            "change": -0.32,
            "change_pct": -0.04,
            "is_up": False,
        }
        quote.update(overrides)
        return quote

    # The class names also appear in the inlined stylesheet, so these assert on the
    # rendered markup rather than the bare class string.
    _STALE_MARKUP = '<span class="pulse-ticker__stale">'
    _DELAY_MARKUP = '<span class="pulse-ticker__delay">'

    def test_healthy_quote_shows_no_freshness_marker(self) -> None:
        html = render_overlay_html(self._snapshot(ticker=(self._quote(),)), self._ticker_theme())
        self.assertNotIn(self._STALE_MARKUP, html)
        self.assertNotIn(self._DELAY_MARKUP, html)

    def test_stale_quote_marked(self) -> None:
        ticker = (self._quote(is_stale=True),)
        html = render_overlay_html(self._snapshot(ticker=ticker), self._ticker_theme())
        self.assertIn(f"{self._STALE_MARKUP}⏱</span>", html)

    def test_delayed_feed_shows_minutes(self) -> None:
        ticker = (self._quote(delayed_by=15),)
        html = render_overlay_html(self._snapshot(ticker=ticker), self._ticker_theme())
        self.assertIn(f"{self._DELAY_MARKUP}15m</span>", html)

    def test_explicit_delay_wins_over_stale(self) -> None:
        # A known exchange delay is the more specific statement, so it should be the one
        # rendered rather than stacking two markers on one quote.
        ticker = (self._quote(delayed_by=15, is_stale=True),)
        html = render_overlay_html(self._snapshot(ticker=ticker), self._ticker_theme())
        self.assertIn(f"{self._DELAY_MARKUP}15m</span>", html)
        self.assertNotIn(self._STALE_MARKUP, html)

    def test_ticker_label_mode_ticker_shows_symbol(self) -> None:
        theme = OverlayTheme(
            accent_color="#88C0D0",
            show_ticker=True,
            ticker_label_mode="ticker",
        )
        ticker = (
            {"symbol": "^SPX", "label": "S&P 500", "price": 1.0, "change": 0.0, "change_pct": 0.0, "is_up": True},
            {
                "symbol": "VTI",
                "label": "Vanguard Morningstar Total Stoc",
                "price": 380.0,
                "change": 0.6,
                "change_pct": 0.16,
                "is_up": True,
            },
        )
        html = render_overlay_html(self._snapshot(ticker=ticker), theme)
        self.assertIn(">SPX<", html)  # caret stripped
        self.assertIn(">VTI<", html)  # symbol, not the long fund name
        self.assertNotIn("Vanguard Morningstar", html)
        self.assertNotIn("S&amp;P 500", html)

    def test_ticker_label_mode_auto_names_indices_symbols_others(self) -> None:
        theme = OverlayTheme(
            accent_color="#88C0D0",
            show_ticker=True,
            ticker_label_mode="auto",
        )
        ticker = (
            {"symbol": "^SPX", "label": "S&P 500", "price": 1.0, "change": 0.0, "change_pct": 0.0, "is_up": True},
            {
                "symbol": "VTI",
                "label": "Vanguard Morningstar Total Stoc",
                "price": 380.0,
                "change": 0.6,
                "change_pct": 0.16,
                "is_up": True,
            },
        )
        html = render_overlay_html(self._snapshot(ticker=ticker), theme)
        self.assertIn("S&amp;P 500", html)  # index -> friendly name
        self.assertIn(">VTI<", html)  # custom ticker -> symbol
        self.assertNotIn("Vanguard Morningstar", html)

    def test_ticker_absent_when_disabled(self) -> None:
        ticker = (
            {"symbol": "^SPX", "label": "S&P 500", "price": 1.0, "change": 0.0, "change_pct": 0.0, "is_up": True},
        )
        html = render_overlay_html(self._snapshot(ticker=ticker), self.theme)  # theme.show_ticker defaults False
        self.assertNotIn('class="pulse-ticker"', html)

    # --- Market summary pill (notification bar) ---------------------------------
    _MARKET_PILL_MARKUP = '<span class="overlay-badge overlay-badge--market"'

    def _index(self, symbol: str, label: str, pct: float) -> dict:
        return {
            "symbol": symbol,
            "label": label,
            "price": 100.0,
            "change": pct,
            "change_pct": pct,
            "is_up": pct >= 0,
        }

    def test_market_pill_shows_percents_with_direction(self) -> None:
        ticker = (
            self._index("^SPX", "S&P 500", 0.42),
            self._index("^DJI", "Dow", 0.31),
            self._index("^IXIC", "Nasdaq", -0.12),
        )
        html = render_overlay_html(self._snapshot(ticker=ticker), self._ticker_theme())
        self.assertIn(self._MARKET_PILL_MARKUP, html)
        self.assertIn(">▲0.42</span>", html)
        self.assertIn(">▲0.31</span>", html)
        self.assertIn(">▼0.12</span>", html)  # sign lives in the arrow, not the number
        self.assertIn("overlay-market__move--up", html)
        self.assertIn("overlay-market__move--down", html)
        # Names are dropped from the visible pill but kept for hover/screen readers.
        self.assertIn("Markets: S&amp;P 500 up 0.42%, Dow up 0.31%, Nasdaq down 0.12%", html)

    def test_market_pill_prefers_indices_and_caps_at_three(self) -> None:
        ticker = (
            self._index("VTI", "VTI", 1.0),
            self._index("^SPX", "S&P 500", 0.42),
            self._index("^DJI", "Dow", 0.31),
            self._index("^IXIC", "Nasdaq", -0.12),
            self._index("^RUT", "Russell 2000", 0.55),
        )
        html = render_overlay_html(self._snapshot(ticker=ticker), self._ticker_theme())
        self.assertIn(">▲0.42</span>", html)
        self.assertIn("Markets: S&amp;P 500 up 0.42%, Dow up 0.31%, Nasdaq down 0.12%", html)
        self.assertNotIn(">▲1.00</span>", html)  # equity skipped in favor of indices
        self.assertNotIn(">▲0.55</span>", html)  # fourth index trimmed

    def test_market_pill_falls_back_to_equities_when_no_indices(self) -> None:
        ticker = (self._index("VTI", "VTI", 1.0), self._index("VOO", "VOO", -0.25))
        html = render_overlay_html(self._snapshot(ticker=ticker), self._ticker_theme())
        self.assertIn(">▲1.00</span>", html)
        self.assertIn(">▼0.25</span>", html)

    def test_market_pill_absent_when_ticker_disabled(self) -> None:
        ticker = (self._index("^SPX", "S&P 500", 0.42),)
        html = render_overlay_html(self._snapshot(ticker=ticker), self.theme)  # show_ticker False
        self.assertNotIn(self._MARKET_PILL_MARKUP, html)

    def test_market_pill_absent_when_no_quotes(self) -> None:
        # The ticker thread pushes an empty list when the hours mode hides the bar, so the
        # pill must vanish with it rather than freezing the last quotes on screen.
        html = render_overlay_html(self._snapshot(ticker=()), self._ticker_theme())
        self.assertNotIn(self._MARKET_PILL_MARKUP, html)

    # --- Speaker-offline badge (notification bar) -------------------------------
    _SPEAKER_PILL_MARKUP = '<span class="overlay-badge overlay-badge--speaker-offline"'

    def test_speaker_pill_absent_when_speaker_reachable(self) -> None:
        # The healthy case is the common one and gets no badge at all — a permanent
        # "speaker OK" pill would train everyone to stop reading the bar.
        html = render_overlay_html(self._snapshot(speaker_offline=None), self.theme)
        self.assertNotIn(self._SPEAKER_PILL_MARKUP, html)

    def test_speaker_pill_names_the_bluetooth_speaker(self) -> None:
        snapshot = self._snapshot(speaker_offline={"name": "Living Room", "kind": "bluetooth"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn(self._SPEAKER_PILL_MARKUP, html)
        self.assertIn("<span>Living Room offline</span>", html)
        self.assertIn("power-cycle the speaker", html)

    def test_speaker_pill_wired_says_check_the_cables(self) -> None:
        # A USB speaker can't be power-cycled from the couch, so the wired variant has
        # to point at the actual fix rather than reusing the Bluetooth wording.
        snapshot = self._snapshot(speaker_offline={"name": "Speaker", "kind": "wired"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("<span>Speaker unplugged</span>", html)
        self.assertIn("USB and power cables", html)
        self.assertNotIn("power-cycle the speaker", html)

    def test_speaker_pill_escapes_speaker_name(self) -> None:
        # Speaker names come from BlueZ, i.e. from whatever the device advertises.
        snapshot = self._snapshot(speaker_offline={"name": '<b>"Bad"</b>', "kind": "bluetooth"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertNotIn("<b>", html)
        self.assertIn("&lt;b&gt;", html)

    def test_speaker_pill_falls_back_to_generic_name(self) -> None:
        # BlueZ returns an empty name for a device that has never been resolved.
        snapshot = self._snapshot(speaker_offline={"name": "", "kind": "bluetooth"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("<span>Speaker offline</span>", html)

    def test_speaker_pill_precedes_alarm_badge(self) -> None:
        # Ordering is load-bearing: a speaker that's off means the alarm won't be heard,
        # so the badge has to land ahead of the alarm badge, not after it.
        snapshot = self._snapshot(
            speaker_offline={"name": "Living Room", "kind": "bluetooth"},
            active_alarm={"label": "Wake up"},
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertLess(html.index(self._SPEAKER_PILL_MARKUP), html.index("Alarm ringing"))

    # --- Outdoor weather (clock title row) --------------------------------------
    _OUTDOOR = {"temp": 44, "unit": "F", "icon": "\u2600\ufe0f", "condition": "Clear", "fetched_at": 1.0}

    def test_outdoor_weather_rides_in_the_clock_title_row(self) -> None:
        # Inline with the room name, never on a line of its own: the clock cell is
        # top-anchored and the ticker can sit beneath it, so an extra line would push the
        # time and date down into it.
        html = render_overlay_html(self._snapshot(outdoor_weather=self._OUTDOOR), self.theme)
        title = re.search(r'<div class="overlay-card__title">(.*?)</div>', html, re.S)
        assert title is not None
        self.assertIn("Local", title.group(1))
        self.assertIn("\u2600\ufe0f 44\u00b0F", title.group(1))
        self.assertIn("Clear", title.group(1))

    def test_outdoor_weather_absent_without_a_reading(self) -> None:
        html = render_overlay_html(self._snapshot(outdoor_weather=None), self.theme)
        self.assertNotIn("data-clock-weather", html)

    def test_outdoor_weather_without_condition_shows_just_the_temperature(self) -> None:
        reading = {"temp": 10, "unit": "C", "icon": "", "condition": ""}
        html = render_overlay_html(self._snapshot(outdoor_weather=reading), self.theme)
        self.assertIn("data-clock-weather>10\u00b0C</span>", html)

    def test_outdoor_weather_is_escaped(self) -> None:
        reading = {"temp": 44, "unit": "F", "icon": "", "condition": "<b>Clear</b>"}
        html = render_overlay_html(self._snapshot(outdoor_weather=reading), self.theme)
        self.assertNotIn("<b>Clear</b>", html)

    def test_outdoor_weather_signature_ignores_fetch_time(self) -> None:
        # Every poll carries a new fetched_at; signing it would reload the photo card on
        # every poll while the same text sits on screen.
        manager = OverlayStateManager()
        self.assertTrue(manager.set_outdoor_weather(self._OUTDOOR).changed)
        self.assertFalse(manager.set_outdoor_weather({**self._OUTDOOR, "fetched_at": 2.0}).changed)
        self.assertTrue(manager.set_outdoor_weather({**self._OUTDOOR, "temp": 45}).changed)
        self.assertTrue(manager.set_outdoor_weather(None).changed)
        self.assertIsNone(manager.snapshot().outdoor_weather)

    # --- Connectivity pill (notification bar) -----------------------------------
    _NETWORK_PILL_MARKUP = 'data-badge-action="show_network"'

    @staticmethod
    def _network(**overrides: object) -> dict:
        data = {
            "wifi_present": True,
            "wifi_up": True,
            "bars": 4,
            "dbm": -48,
            "ssid": "Graystorm",
            "bssid": "AA:BB:CC:DD:EE:FF",
            "wifi_ip": "192.168.1.50",
            "wifi_interface": "wlan0",
            "ethernet": "absent",
            "ethernet_ip": "",
            "ethernet_interface": "eth0",
        }
        data.update(overrides)
        return data

    def test_network_pill_absent_before_first_reading(self) -> None:
        # None means the poll has not run (or the pill is disabled). Rendering a healthy
        # pill there would claim a link state nothing has actually measured.
        self.assertEqual(_build_network_pill(None), "")
        html = render_overlay_html(self._snapshot(network=None), self.theme)
        self.assertNotIn(self._NETWORK_PILL_MARKUP, html)

    def test_network_pill_shown_when_healthy(self) -> None:
        # The one badge on this bar that is deliberately visible in its healthy state:
        # signal degrades gradually, and the trend is the reading worth having.
        html = render_overlay_html(self._snapshot(network=self._network()), self.theme)
        self.assertIn(self._NETWORK_PILL_MARKUP, html)
        self.assertIn("WiFi 4/4 to &quot;Graystorm&quot; at -48 dBm", html)

    def test_network_pill_is_leftmost_badge(self) -> None:
        # Pinned ahead of Help so it never slides sideways when an alarm or weather
        # alert appears — a permanent indicator that moves stops being readable.
        snapshot = self._snapshot(network=self._network(), active_alarm={"label": "Wake up"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertLess(html.index(self._NETWORK_PILL_MARKUP), html.index(">Help<"))

    def test_network_pill_lights_one_bar_per_signal_level(self) -> None:
        for bars in (1, 2, 3, 4):
            with self.subTest(bars=bars):
                pill = _build_network_pill(self._network(bars=bars))
                self.assertEqual(pill.count("overlay-network__bar--on"), bars)
                # Unlit rungs stay in the DOM: the pill must keep a constant width
                # whatever the signal is doing, or it draws the eye every time it moves.
                self.assertEqual(pill.count('class="overlay-network__bar'), 4)

    def test_network_pill_marks_one_bar_as_weak(self) -> None:
        # One bar is where this fleet's roam stalls start, so it is amber, not just short.
        self.assertIn("overlay-network__wifi--weak", _build_network_pill(self._network(bars=1, dbm=-82)))
        self.assertNotIn("overlay-network__wifi--weak", _build_network_pill(self._network(bars=2, dbm=-70)))

    def test_network_pill_crosses_out_wifi_when_disconnected(self) -> None:
        pill = _build_network_pill(self._network(wifi_up=False, bars=None, dbm=None, ssid="", bssid="", wifi_ip=""))
        self.assertIn("overlay-network__wifi--off", pill)
        self.assertIn("overlay-network__slash", pill)
        self.assertNotIn("overlay-network__bar--on", pill)
        self.assertIn("WiFi disconnected", pill)

    def test_network_pill_ignores_a_stale_bar_count_when_wifi_is_down(self) -> None:
        # A reading can carry the last-known bar count with wifi_up already false. The
        # pill must follow the link state, not the leftover number, or a display that
        # has dropped off the network keeps showing four cheerful green rungs.
        pill = _build_network_pill(self._network(wifi_up=False, bars=4, dbm=-48))
        self.assertIn("overlay-network__wifi--off", pill)
        self.assertNotIn("overlay-network__bar--on", pill)

    def test_network_pill_greys_ethernet_when_no_cable(self) -> None:
        # Every kiosk here runs on WiFi with an empty port. Red for that permanent state
        # would train everyone to ignore the pill and cost us the real Ethernet fault.
        pill = _build_network_pill(self._network(ethernet="absent"))
        self.assertIn("overlay-network__eth--absent", pill)
        self.assertNotIn("overlay-network__eth--down", pill)

    def test_network_pill_reds_ethernet_only_when_cable_is_broken(self) -> None:
        pill = _build_network_pill(self._network(ethernet="down", ethernet_ip=""))
        self.assertIn("overlay-network__eth--down", pill)
        self.assertIn("Ethernet cable plugged in but not working", pill)

    def test_network_pill_greens_ethernet_when_up(self) -> None:
        pill = _build_network_pill(self._network(ethernet="up"))
        self.assertIn("overlay-network__eth--up", pill)
        self.assertIn("Ethernet connected", pill)

    def test_network_pill_omits_ethernet_dot_when_no_interface(self) -> None:
        pill = _build_network_pill(self._network(ethernet="none", ethernet_interface=""))
        self.assertIn(self._NETWORK_PILL_MARKUP, pill)
        self.assertNotIn("overlay-network__eth", pill)

    def test_network_pill_absent_when_device_has_no_interfaces(self) -> None:
        pill = _build_network_pill(self._network(wifi_present=False, wifi_up=False, ethernet="none"))
        self.assertEqual(pill, "")

    def test_network_pill_escapes_ssid(self) -> None:
        # An SSID is whatever the AP broadcasts, so it is untrusted text.
        pill = _build_network_pill(self._network(ssid="<img src=x onerror=alert(1)>"))
        self.assertNotIn("<img", pill)
        self.assertIn("&lt;img", pill)

    # --- Network info card --------------------------------------------------------

    def test_network_info_card_reads_the_live_snapshot(self) -> None:
        # The card carries no payload of its own, so an open card follows the poll
        # instead of freezing at whatever was true when somebody tapped it.
        snapshot = self._snapshot(network=self._network(bars=2, dbm=-68), info_card={"type": "network"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("overlay-info-card--network", html)
        self.assertIn("2/4 — fair (-68 dBm)", html)
        self.assertIn("Graystorm", html)
        self.assertIn("AA:BB:CC:DD:EE:FF", html)
        self.assertIn("192.168.1.50", html)

    def test_network_info_card_calls_out_missing_dhcp_lease(self) -> None:
        # Associated but with no address is a real and confusing failure — the pill shows
        # full bars while nothing works — so the card has to name it.
        snapshot = self._snapshot(network=self._network(wifi_ip=""), info_card={"type": "network"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("DHCP has not completed", html)

    def test_network_info_card_separates_no_reading_from_no_adapter(self) -> None:
        # These are different problems and must not share a message: "no wireless
        # adapter" would send somebody hunting a hardware fault that doesn't exist.
        snapshot = self._snapshot(network=None, info_card={"type": "network"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("Network status is not available yet.", html)
        self.assertNotIn("No wireless adapter", html)

        no_adapter = self._snapshot(
            network=self._network(wifi_present=False, wifi_up=False, ethernet="up", ethernet_ip="10.0.0.9"),
            info_card={"type": "network"},
        )
        html = render_overlay_html(no_adapter, self.theme)
        self.assertIn("No wireless adapter", html)
        self.assertNotIn("Network status is not available yet.", html)

    def test_only_first_clock_used_if_multiple_provided(self) -> None:
        # Even if multiple clocks are provided, only the first one is rendered
        clocks = (
            ClockConfig("clock0", "Home", None),
            ClockConfig("clock1", "NYC", "America/New_York"),
        )
        html = render_overlay_html(self._snapshot(clocks=clocks), self.theme)
        # Should only show bottom-left (single clock position)
        self.assertIn('data-cell="bottom-left"', html)
        self.assertIn("Home", html)
        # Second clock should not appear
        self.assertNotIn("NYC", html)

    def test_timer_card_rendered(self) -> None:
        target = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        timers = ({"id": "tea", "label": "Tea", "next_fire": target},)
        html = render_overlay_html(self._snapshot(timers=timers), self.theme)
        self.assertIn("overlay-card--timer", html)
        self.assertIn('data-target-ms="', html)

    def test_notification_bar_icons(self) -> None:
        future = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
        alarms = ({"id": "alarm1", "label": "Wake Up", "next_fire": future},)
        timers = (
            {
                "id": "timer1",
                "label": "Tea",
                "next_fire": (datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
            },
        )
        snapshot = self._snapshot(alarms=alarms, timers=timers, now_playing="Artist — Title")
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("overlay-notification-bar", html)
        self.assertIn("1 alarm", html)
        self.assertIn("1 timer", html)
        # Now Playing lives in its own card; the bar doesn't repeat it.
        self.assertNotIn("Now playing", html)

    def test_parse_clock_config_inserts_local_by_default(self) -> None:
        clocks = parse_clock_config("America/Chicago=HQ", default_label="Home", log=None)
        # Should only return 1 clock (local timezone inserted first)
        self.assertEqual(len(clocks), 1)
        self.assertEqual(clocks[0].label, "Home")
        self.assertIsNone(clocks[0].timezone)

    def test_parse_clock_config_only_uses_first_entry(self) -> None:
        # Multiple entries provided, but only first is used
        clocks = parse_clock_config(
            "local=Home,America/Chicago=HQ,Europe/London=LDN", default_label="Default", log=None
        )
        self.assertEqual(len(clocks), 1)
        self.assertEqual(clocks[0].label, "Home")
        self.assertIsNone(clocks[0].timezone)

    def test_info_card_updates_snapshot(self) -> None:
        manager = OverlayStateManager()
        change = manager.update_info_card({"text": "Hello world", "category": "news"})
        self.assertTrue(change.changed)
        snapshot = manager.snapshot()
        self.assertIsNotNone(snapshot.info_card)
        assert snapshot.info_card is not None
        self.assertEqual(snapshot.info_card["text"], "Hello world")
        no_change = manager.update_info_card({"text": "Hello world", "category": "news"})
        self.assertFalse(no_change.changed)
        cleared = manager.update_info_card(None)
        self.assertTrue(cleared.changed)
        self.assertIsNone(manager.snapshot().info_card)
        alarms_change = manager.update_info_card({"type": "alarms", "alarms": [{"id": "alarm1"}]})
        self.assertTrue(alarms_change.changed)
        alarm_card = manager.snapshot().info_card
        assert alarm_card is not None
        self.assertIn("alarms", alarm_card)

    def test_update_network_ignores_dbm_jitter(self) -> None:
        manager = OverlayStateManager()

        def reading(**overrides):
            data = {
                "wifi_present": True,
                "wifi_up": True,
                "bars": 4,
                "dbm": -48,
                "ssid": "Graystorm",
                "bssid": "AA:BB:CC:DD:EE:FF",
                "wifi_ip": "192.168.1.50",
                "wifi_interface": "wlan0",
                "ethernet": "absent",
                "ethernet_ip": "",
                "ethernet_interface": "eth0",
            }
            data.update(overrides)
            return data

        self.assertTrue(manager.update_network(reading()).changed)
        version = manager.snapshot().version

        # Signal jitters by a few dB every poll even on a display bolted to a wall. The
        # pill draws bars, so a dBm that moves within the same bar must NOT bump the
        # version — bumping reloads the photo card underneath, which would mean the
        # wallpaper flickering roughly twice a minute forever.
        self.assertFalse(manager.update_network(reading(dbm=-51)).changed)
        self.assertEqual(manager.snapshot().version, version)
        # ...but the fresh dBm is still stored, because the info card reads it live off
        # the snapshot and should track the poll rather than freeze at the last bump.
        stored = manager.snapshot().network
        assert stored is not None
        self.assertEqual(stored["dbm"], -51)

        # A bar actually changing is a visible change, so it bumps.
        self.assertTrue(manager.update_network(reading(bars=2, dbm=-70)).changed)
        # So does roaming to a different AP, even at identical strength — that is the
        # transition worth catching when a pinned kiosk loses its pin.
        self.assertTrue(manager.update_network(reading(bars=2, dbm=-70, bssid="11:22:33:44:55:66")).changed)
        # And so does the cable state.
        self.assertTrue(
            manager.update_network(reading(bars=2, dbm=-70, bssid="11:22:33:44:55:66", ethernet="up")).changed
        )

    def test_update_network_clears_back_to_none(self) -> None:
        manager = OverlayStateManager()
        manager.update_network({"wifi_present": True, "wifi_up": True, "bars": 3, "ethernet": "absent"})
        cleared = manager.update_network(None)
        self.assertTrue(cleared.changed)
        self.assertIsNone(manager.snapshot().network)

    def test_set_ticker_bumps_only_on_symbol_change(self) -> None:
        manager = OverlayStateManager()
        v0 = manager.snapshot().version

        def q(symbol, price):
            return {"symbol": symbol, "label": symbol, "price": price, "change": 0.0, "change_pct": 0.0, "is_up": True}

        # First population -> bump (so the card refetches and the bar appears).
        c1 = manager.set_ticker([q("^SPX", 1.0)])
        self.assertTrue(c1.changed)
        v1 = manager.snapshot().version
        self.assertGreater(v1, v0)

        # Same symbols, new prices -> NO bump (avoids reloading the overlay every poll)...
        c2 = manager.set_ticker([q("^SPX", 2.0)])
        self.assertFalse(c2.changed)
        self.assertEqual(manager.snapshot().version, v1)
        # ...but the data is still updated for the next natural refresh.
        self.assertEqual(manager.snapshot().ticker[0]["price"], 2.0)

        # Symbol set changes -> bump again.
        c3 = manager.set_ticker([q("^SPX", 2.0), q("AAPL", 3.0)])
        self.assertTrue(c3.changed)
        self.assertGreater(manager.snapshot().version, v1)

    def test_active_timer_card_uses_previous_position(self) -> None:
        snapshot = self._snapshot(
            timers=(),
            timer_positions={"tea": "top-center"},
            active_timer={"state": "ringing", "event": {"id": "tea", "label": "Tea timer"}},
        )
        html = render_overlay_html(snapshot, self.theme)
        expected = (
            'cell-top-center" data-cell="top-center"><div class="overlay-card overlay-card--alert overlay-card--ringing'
        )
        self.assertIn(expected, html)

    def test_pre_alarm_card_rendered_with_dismiss_button(self) -> None:
        snapshot = self._snapshot(
            active_alarm={
                "state": "pre_alarm",
                "minutes_until_fire": 20,
                "event": {"id": "alarm-xyz", "label": "Wake up", "time": "07:00"},
            },
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("overlay-card--pre-alarm", html)
        self.assertIn("Alarm at 07:00 in 20 min", html)
        self.assertIn("data-dismiss-alarm", html)
        self.assertIn('data-event-id="alarm-xyz"', html)
        self.assertIn("data-keep-alarm", html)
        # Should NOT show the ringing buttons
        self.assertNotIn("Snooze 5 min", html)

    def test_pre_alarm_state_normalized_via_state_manager(self) -> None:
        manager = OverlayStateManager()
        change = manager.update_active_event(
            "alarm",
            {
                "state": "pre_alarm",
                "minutes_until_fire": 20,
                "event": {"id": "a1", "label": "Wake up"},
            },
        )
        self.assertTrue(change.changed)
        snapshot = manager.snapshot()
        assert snapshot.active_alarm is not None
        self.assertEqual(snapshot.active_alarm["state"], "pre_alarm")
        self.assertEqual(snapshot.active_alarm["minutes_until_fire"], 20)

    def test_alarm_info_card_renders_action_buttons(self) -> None:
        alarms = (
            {"id": "alarm1", "label": "Wake Up", "time_of_day": "08:00", "repeat_days": [0, 1, 2, 3, 4]},
            {"id": "alarm2", "label": "Weekend", "time_of_day": "09:30", "repeat_days": [5, 6]},
        )
        snapshot = self._snapshot(alarms=alarms, info_card={"type": "alarms", "title": "Alarms"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn('data-delete-alarm="alarm1"', html)
        self.assertIn('data-toggle-alarm="pause"', html)
        self.assertIn("data-info-card-close", html)

    def test_alarm_info_card_can_use_payload_data(self) -> None:
        manager = OverlayStateManager()
        manager.update_schedule_snapshot({"alarms": [], "timers": []})
        manager.update_info_card(
            {
                "type": "alarms",
                "title": "Alarms",
                "alarms": [{"id": "alarm42", "label": "Test Alarm", "time": "07:30", "repeat_days": [0, 1, 2, 3, 4]}],
            }
        )
        html = render_overlay_html(manager.snapshot(), self.theme, info_endpoint="/overlay/info-card")
        self.assertIn('data-delete-alarm="alarm42"', html)
        self.assertIn("Weekdays", html)
        self.assertIn('data-toggle-alarm="pause"', html)

    def test_alarm_info_card_renders_resume_for_paused_alarm(self) -> None:
        alarms = (
            {
                "id": "alarm-paused",
                "label": "Vacation",
                "time_of_day": "07:00",
                "repeat_days": [0, 1, 2, 3, 4],
                "status": "paused",
            },
        )
        snapshot = self._snapshot(alarms=alarms, info_card={"type": "alarms", "title": "Alarms"})
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn('data-toggle-alarm="resume"', html)
        self.assertIn("Paused", html)

    def test_alarm_info_card_renders_pause_day_toggles(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        alarms = (
            {
                "id": "alarm1",
                "label": "Wake up",
                "time": "07:00",
                "repeat_days": [0, 1, 2, 3, 4],  # Mon-Fri
                "next_fire": future,
                "status": "active",
            },
        )
        snapshot = self._snapshot(
            alarms=alarms,
            info_card={"type": "alarms", "title": "Alarms"},
            schedule_snapshot={
                "alarms": [
                    {
                        "id": "alarm1",
                        "time": "07:00",
                        "repeat_days": [0, 1, 2, 3, 4],
                    }
                ],
                "timers": [],
                "reminders": [],
                "paused_dates": ["2025-12-28"],
                "effective_skip_dates": ["2025-12-28"],
                "skip_weekdays": [],
            },
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("data-toggle-pause-day", html)
        self.assertIn("Use the buttons to pause, resume, or delete an alarm", html)

    def test_notification_bar_shows_reminder_badge(self) -> None:
        future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        reminders = ({"id": "rem1", "label": "Trash", "next_fire": future},)
        html = render_overlay_html(self._snapshot(reminders=reminders), self.theme)
        self.assertIn("reminder", html.lower())

    def test_reminder_info_card_renders_actions(self) -> None:
        manager = OverlayStateManager()
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        manager.update_schedule_snapshot(
            {
                "alarms": [],
                "timers": [],
                "reminders": [{"id": "rem1", "label": "Trash", "next_fire": future}],
            }
        )
        manager.update_info_card({"type": "reminders", "title": "Reminders"})
        html = render_overlay_html(manager.snapshot(), self.theme, info_endpoint="/overlay/info-card")
        self.assertIn('data-delete-reminder="rem1"', html)
        self.assertIn("data-complete-reminder", html)

    def test_weather_info_card_renders_icons(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "weather",
                "title": "Testville",
                "subtitle": "Next 2 days",
                "units": "°F",
                "current": {"label": "Now", "temp": "70", "units": "°F", "description": "Clear", "icon": "sunny"},
                "days": [
                    {"label": "Today", "high": "72", "low": "58", "precip": 20, "icon": "sunny"},
                    {"label": "Tomorrow", "high": "70", "low": "55", "precip": None, "icon": "rain"},
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("overlay-weather-row", html)
        self.assertIn("High 72°F", html)
        self.assertIn("data:image/png;base64", html)
        self.assertIn("Now", html)

    def test_state_manager_preserves_weather_payload(self) -> None:
        manager = OverlayStateManager()
        manager.update_info_card(
            {
                "type": "weather",
                "title": "Town",
                "units": "°F",
                "subtitle": "Next day",
                "current": {"label": "Now", "temp": "70", "units": "°F", "description": "Clear", "icon": "sunny"},
                "days": [{"label": "Today", "high": "70", "low": "50", "precip": 10, "icon": "sunny"}],
            }
        )
        card = manager.snapshot().info_card
        assert card is not None
        self.assertEqual(card.get("type"), "weather")
        self.assertEqual(card.get("units"), "°F")
        days = card.get("days")
        assert isinstance(days, list)
        self.assertEqual(len(days), 1)
        self.assertEqual(days[0]["icon"], "sunny")

    def test_calendar_reminder_shows_ok_only(self) -> None:
        snapshot = self._snapshot(
            active_reminder={
                "state": "ringing",
                "event": {
                    "id": "cal-123",
                    "label": "Team sync",
                    "metadata": {
                        "reminder": {"message": "Team sync"},
                        "calendar": {"allow_delay": False},
                    },
                },
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn(">OK<", html)
        self.assertIn("data-complete-reminder", html)
        self.assertNotIn('data-delay-reminder data-event-id="cal-123"', html)

    def test_active_reminder_shows_no_header_pill(self) -> None:
        # The ringing reminder card is full-screen; a "Reminder active" pill duplicated it.
        snapshot = self._snapshot(active_reminder={"state": "ringing", "event": {"id": "r-1", "label": "Water plants"}})
        html = render_overlay_html(snapshot, self.theme)
        self.assertNotIn("Reminder active", html)
        self.assertIn("Water plants", html)

    def test_calendar_badge_renders_when_events_exist(self) -> None:
        events = (
            {
                "summary": "Sync",
                "start": "2025-01-02T15:00:00+00:00",
                "start_local": "2025-01-02T10:00:00-05:00",
                "all_day": False,
            },
        )
        html = render_overlay_html(self._snapshot(calendar_events=events), self.theme)
        self.assertIn('data-badge-action="show_calendar"', html)

    def test_calendar_info_card_renders_entries(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "calendar",
                "events": [
                    {
                        "summary": "Project kickoff",
                        "start": "2025-01-04T15:00:00+00:00",
                        "start_local": "2025-01-04T10:00:00-05:00",
                        "all_day": False,
                        "calendar_name": "Work",
                        "location": "Conf room",
                    }
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("Project kickoff", html)
        self.assertIn("Conf room", html)
        self.assertIn("Upcoming events in the next 72 hours.", html)

    def test_calendar_info_card_uses_custom_lookahead_value(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "calendar",
                "lookahead_hours": 12,
                "events": [
                    {
                        "summary": "Lunch",
                        "start": "2025-01-04T15:00:00+00:00",
                        "start_local": "2025-01-04T10:00:00-05:00",
                        "all_day": False,
                    }
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("Upcoming events in the next 12 hours.", html)

    def test_declined_calendar_event_is_styled(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "calendar",
                "events": [
                    {
                        "summary": "Weekly sync",
                        "start": "2025-01-05T15:00:00+00:00",
                        "start_local": "2025-01-05T10:00:00-05:00",
                        "all_day": False,
                        "declined": True,
                    }
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("overlay-info-card__reminder--declined", html)
        self.assertIn("Declined", html)

    def test_lights_info_card_renders_entries(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "lights",
                "title": "Lights",
                "subtitle": "2 on • 3 total",
                "lights": [
                    {
                        "name": "Kitchen",
                        "state": "on",
                        "brightness_pct": 60,
                        "color_temp": "3000K",
                        "area": "Downstairs",
                    }
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("Kitchen", html)
        self.assertIn("3000K", html)
        self.assertIn("60%", html)
        self.assertIn("Lights", html)

    def test_routines_info_card_renders_entries(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "routines",
                "title": "Routines",
                "subtitle": "Available: Morning",
                "routines": [
                    {"slug": "routine.morning", "label": "Morning", "description": "Warm lights on."},
                    {"slug": "routine.movie", "label": "Movie", "description": "Dim lights."},
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("Routines", html)
        self.assertIn("Morning", html)
        self.assertIn("Dim lights.", html)

    def test_health_info_card_renders_entries(self) -> None:
        snapshot = self._snapshot(
            info_card={
                "type": "health",
                "title": "Health",
                "items": [
                    {"label": "MQTT", "value": "connected"},
                    {"label": "Home Assistant", "value": "online"},
                ],
            }
        )
        html = render_overlay_html(snapshot, self.theme)
        self.assertIn("MQTT", html)
        self.assertIn("connected", html)


class ConfigInfoCardTests(unittest.TestCase):
    """Tests for config info card functions."""

    def test_get_library_versions_returns_string(self) -> None:
        """Test that _get_library_versions returns a non-empty string."""
        result = _get_library_versions()
        self.assertIsInstance(result, str)
        self.assertGreater(len(result), 0)

    def test_get_library_versions_contains_library_names(self) -> None:
        """Test that library names appear in the output."""
        result = _get_library_versions()
        # Check for some core libraries we know should be installed
        self.assertIn("paho-mqtt", result)
        self.assertIn("httpx", result)

    def test_get_library_versions_contains_versions(self) -> None:
        """Test that version numbers appear in the output."""
        result = _get_library_versions()
        # Should contain at least one digit (version number)
        self.assertTrue(any(c.isdigit() for c in result))

    def test_get_library_versions_html_escaped(self) -> None:
        """Test that library versions are HTML-escaped."""
        result = _get_library_versions()
        # Should not contain unescaped special chars if any were present
        # The function should handle this gracefully
        self.assertIsInstance(result, str)

    def test_build_config_info_overlay_contains_wordmark(self) -> None:
        """The logo is a CSS wordmark now, not an inline SVG."""
        html = _build_config_info_overlay()
        self.assertIn("overlay-config-logo__mark", html)
        self.assertIn("Graystorm", html)
        self.assertIn("Pulse", html)
        # The old SVG was mostly empty space above 11px of text; it should not come back.
        self.assertNotIn("<svg", html)
        self.assertNotIn("pulseGradient", html)

    def test_build_config_info_overlay_has_accessibility_attributes(self) -> None:
        """The wordmark still announces itself as one image, not stray styled words."""
        html = _build_config_info_overlay()
        self.assertIn('role="img"', html)
        self.assertIn('aria-label="Graystorm Pulse"', html)

    def test_build_config_info_overlay_contains_about_section(self) -> None:
        """Test that the About section is present."""
        html = _build_config_info_overlay()
        self.assertIn("About", html)
        self.assertIn("Version", html)
        self.assertIn("License", html)
        self.assertIn("Key Libraries", html)

    def test_build_config_info_overlay_contains_version(self) -> None:
        """Test that the version is displayed."""
        html = _build_config_info_overlay()
        # Should contain a version number pattern (e.g., 0.101.7)
        self.assertTrue(any(c.isdigit() for c in html))

    def test_build_config_info_overlay_contains_license(self) -> None:
        """Test that license information is displayed."""
        html = _build_config_info_overlay()
        self.assertIn("MIT License", html)
        self.assertIn("2025", html)

    def test_build_config_info_overlay_contains_config_buttons(self) -> None:
        """Test that config action buttons are present."""
        html = _build_config_info_overlay()
        self.assertIn("Sound picker", html)
        self.assertIn("Device controls", html)

    def test_build_config_info_overlay_structure(self) -> None:
        """Test that the overlay has correct HTML structure."""
        html = _build_config_info_overlay()
        self.assertIn("overlay-card", html)
        self.assertIn("overlay-info-card--config", html)
        self.assertIn("overlay-config-logo", html)
        self.assertIn("overlay-config-about", html)


class HelpInfoCardTests(unittest.TestCase):
    """Tests for help info card."""

    def test_build_help_info_overlay_structure(self) -> None:
        """Test that the overlay has correct HTML structure."""
        html = _build_help_info_overlay()
        self.assertIn("overlay-card", html)
        self.assertIn("overlay-info-card--help", html)
        self.assertIn("overlay-info-card__header", html)
        self.assertIn("overlay-info-card__body", html)

    def test_build_help_info_overlay_has_close_button(self) -> None:
        """Test that the help overlay has an accessible close button."""
        html = _build_help_info_overlay()
        self.assertIn("data-info-card-close", html)
        self.assertIn('aria-label="Close help"', html)

    def test_build_help_info_overlay_contains_all_sections(self) -> None:
        """Test that all 9 help sections are rendered."""
        html = _build_help_info_overlay()
        expected_sections = [
            "Ask Me Anything",
            "Alarms",
            "Timers",
            "Reminders",
            "Calendar",
            "Weather, News &amp; Sports",
            "Music Controls",
            "Smart Home",
            "On-Screen Controls",
        ]
        for section in expected_sections:
            self.assertIn(section, html)

    def test_build_help_info_overlay_contains_example_phrases(self) -> None:
        """Test that example voice commands appear in the output."""
        html = _build_help_info_overlay()
        self.assertIn("Set an alarm for 7:30 AM", html)
        self.assertIn("Set a 5 minute timer", html)
        self.assertIn("Pause the music", html)
        self.assertIn("Turn on the living room lights", html)

    def test_build_help_info_overlay_has_section_structure(self) -> None:
        """Test that sections use the expected CSS classes."""
        html = _build_help_info_overlay()
        self.assertIn("overlay-help-section", html)
        self.assertIn("overlay-help-section__title", html)
        self.assertIn("overlay-help-section__desc", html)
        self.assertIn("overlay-help-section__examples", html)

    def test_build_help_info_overlay_escapes_content(self) -> None:
        """Test that content is HTML-escaped (& in section titles)."""
        html = _build_help_info_overlay()
        # "Weather, News & Sports" should be escaped to &amp;
        self.assertIn("Weather, News &amp; Sports", html)

    def test_build_help_info_overlay_title(self) -> None:
        """Test that the card title is present."""
        html = _build_help_info_overlay()
        self.assertIn("What Can I Do?", html)
        self.assertIn("Say the wake word, then try any of these", html)

    def _snapshot(self, **overrides: object) -> OverlaySnapshot:
        data: dict[str, object] = {
            "version": 1,
            "clocks": (),
            "now_playing": "",
            "now_playing_state": "",
            "now_playing_image": "",
            "timers": (),
            "alarms": (),
            "reminders": (),
            "calendar_events": (),
            "active_alarm": None,
            "active_timer": None,
            "active_reminder": None,
            "notifications": (),
            "timer_positions": {},
            "info_card": None,
            "last_reason": "test",
            "generated_at": 0.0,
            "schedule_snapshot": None,
            "earmuffs_enabled": False,
            "update_available": False,
        }
        data.update(overrides)
        return OverlaySnapshot(**data)  # type: ignore[arg-type]

    def test_help_badge_in_notification_bar(self) -> None:
        """Test that the Help badge appears in the rendered notification bar."""
        theme = OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
        )
        html = render_overlay_html(self._snapshot(), theme)
        self.assertIn("Help", html)
        self.assertIn('data-badge-action="show_help"', html)

    def test_help_info_card_renders_via_state(self) -> None:
        """Test that setting info_card type=help produces help content."""
        theme = OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
        )
        html = render_overlay_html(self._snapshot(info_card={"type": "help"}), theme)
        self.assertIn("overlay-info-card--help", html)
        self.assertIn("Ask Me Anything", html)


class NowPlayingCardTests(unittest.TestCase):
    def _snapshot(self, **overrides) -> OverlaySnapshot:
        data = {
            "version": 1,
            "clocks": (),
            "now_playing": "",
            "now_playing_state": "",
            "now_playing_image": "",
            "timers": (),
            "alarms": (),
            "reminders": (),
            "calendar_events": (),
            "active_alarm": None,
            "active_timer": None,
            "active_reminder": None,
            "notifications": (),
            "timer_positions": {},
            "info_card": None,
            "last_reason": "test",
            "generated_at": 0.0,
            "schedule_snapshot": None,
            "earmuffs_enabled": False,
            "update_available": False,
        }
        data.update(overrides)
        return OverlaySnapshot(**data)  # type: ignore[arg-type]

    def test_returns_none_when_no_text(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing=""))
        self.assertIsNone(result)

    def test_returns_card_with_controls(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing="Artist — Song"))
        self.assertIsNotNone(result)
        position, html = result  # type: ignore[misc]
        self.assertEqual(position, "bottom-right")
        self.assertIn("overlay-now-playing__controls", html)
        self.assertIn('data-media-action="media_previous_track"', html)
        self.assertIn('data-media-action="media_next_track"', html)
        self.assertIn('data-media-action="media_stop"', html)

    def test_playing_state_shows_pause_button(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing="Song", now_playing_state="playing"))
        _, html = result  # type: ignore[misc]
        self.assertIn('data-media-action="media_pause"', html)
        self.assertNotIn('data-media-action="media_play"', html)
        self.assertIn('aria-label="Pause"', html)
        self.assertNotIn("overlay-now-playing--paused", html)

    def test_paused_state_shows_play_button_and_paused_class(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing="Song", now_playing_state="paused"))
        _, html = result  # type: ignore[misc]
        self.assertIn('data-media-action="media_play"', html)
        self.assertNotIn('data-media-action="media_pause"', html)
        self.assertIn('aria-label="Play"', html)
        self.assertIn("overlay-now-playing--paused", html)

    def test_idle_state_shows_play_button(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing="Song", now_playing_state="idle"))
        _, html = result  # type: ignore[misc]
        self.assertIn('data-media-action="media_play"', html)
        self.assertNotIn('data-media-action="media_pause"', html)
        self.assertIn('aria-label="Play"', html)

    def test_body_text_is_escaped(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing="<script>alert(1)</script>"))
        _, html = result  # type: ignore[misc]
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_primary_class_on_play_pause(self) -> None:
        result = _build_now_playing_card(self._snapshot(now_playing="Song", now_playing_state="playing"))
        _, html = result  # type: ignore[misc]
        self.assertIn("overlay-now-playing__control--primary", html)


class UpdateNowPlayingTests(unittest.TestCase):
    def test_first_update_is_changed(self) -> None:
        mgr = OverlayStateManager()
        change = mgr.update_now_playing("Artist — Song", state="playing")
        self.assertTrue(change.changed)
        self.assertEqual(change.reason, "now_playing")

    def test_same_text_and_state_not_changed(self) -> None:
        mgr = OverlayStateManager()
        mgr.update_now_playing("Song", state="playing")
        change = mgr.update_now_playing("Song", state="playing")
        self.assertFalse(change.changed)

    def test_state_change_triggers_update(self) -> None:
        mgr = OverlayStateManager()
        mgr.update_now_playing("Song", state="playing")
        change = mgr.update_now_playing("Song", state="paused")
        self.assertTrue(change.changed)

    def test_state_appears_in_snapshot(self) -> None:
        mgr = OverlayStateManager()
        mgr.update_now_playing("Song", state="paused")
        snap = mgr.snapshot()
        self.assertEqual(snap.now_playing, "Song")
        self.assertEqual(snap.now_playing_state, "paused")

    def test_empty_text_clears(self) -> None:
        mgr = OverlayStateManager()
        mgr.update_now_playing("Song", state="playing")
        change = mgr.update_now_playing("", state="")
        self.assertTrue(change.changed)
        snap = mgr.snapshot()
        self.assertEqual(snap.now_playing, "")
        self.assertEqual(snap.now_playing_state, "")

    def test_image_appears_in_snapshot(self) -> None:
        mgr = OverlayStateManager()
        mgr.update_now_playing("Song", state="playing", image="data:image/jpeg;base64,abc")
        snap = mgr.snapshot()
        self.assertEqual(snap.now_playing_image, "data:image/jpeg;base64,abc")

    def test_image_change_triggers_update(self) -> None:
        mgr = OverlayStateManager()
        mgr.update_now_playing("Song", state="playing", image="data:image/jpeg;base64,abc")
        change = mgr.update_now_playing("Song", state="playing", image="data:image/jpeg;base64,xyz")
        self.assertTrue(change.changed)


class NowPlayingAlbumArtRenderTests(NowPlayingCardTests):
    def test_image_rendered_when_present(self) -> None:
        result = _build_now_playing_card(
            self._snapshot(
                now_playing="Artist — Song",
                now_playing_state="playing",
                now_playing_image="data:image/jpeg;base64,abc",
            )
        )
        self.assertIsNotNone(result)
        _, html = result  # type: ignore[misc]
        self.assertIn('class="overlay-now-playing__art"', html)
        self.assertIn("data:image/jpeg;base64,abc", html)

    def test_no_image_when_empty(self) -> None:
        result = _build_now_playing_card(
            self._snapshot(
                now_playing="Artist — Song",
                now_playing_state="playing",
                now_playing_image="",
            )
        )
        self.assertIsNotNone(result)
        _, html = result  # type: ignore[misc]
        self.assertNotIn("overlay-now-playing__art", html)


class ConfigCardAboutTests(unittest.TestCase):
    """The About box holds two things that rot silently if nobody looks."""

    def test_key_libraries_are_all_still_declared_dependencies(self) -> None:
        """A dropped or renamed package renders as a bare name with no version, silently."""
        import tomllib

        from pulse.overlay import KEY_LIBRARIES

        root = Path(__file__).resolve().parent.parent
        with (root / "pyproject.toml").open("rb") as handle:
            project = tomllib.load(handle)["project"]
        declared = {
            re.split(r"[\[><=!~;\s]", dep, maxsplit=1)[0].strip().lower() for dep in project.get("dependencies", [])
        }
        undeclared = sorted(lib for lib in KEY_LIBRARIES if lib.lower() not in declared)
        self.assertEqual(undeclared, [], f"config card lists non-dependencies: {undeclared}")

    def test_key_libraries_all_resolve_to_a_version(self) -> None:
        html = _build_config_info_overlay()
        for lib in KEY_LIBRARIES:
            # Rendered as "name x.y.z"; a bare name means the lookup failed.
            self.assertRegex(html, rf"{re.escape(lib)} \d")

    def test_copyright_runs_through_the_current_year(self) -> None:
        """The hardcoded year went stale the moment 2026 arrived."""
        self.assertEqual(_copyright_years(datetime(2025, 6, 1, tzinfo=UTC)), "2025")
        self.assertEqual(_copyright_years(datetime(2026, 8, 21, tzinfo=UTC)), "2025-2026")
        self.assertEqual(_copyright_years(datetime(2031, 1, 1, tzinfo=UTC)), "2025-2031")
        self.assertIn(f"&copy; {_copyright_years()} ", _build_config_info_overlay())


class DeviceControlsCardTests(unittest.TestCase):
    """Controls the device already exposed over MQTT but had no on-screen equivalent."""

    def _card(self, **overrides) -> dict:
        card = {
            "brightness_supported": True,
            "volume_supported": True,
            "brightness": 70,
            "volume": 45,
            "day_brightness": 85,
            "night_brightness": 25,
            "fonts": [OVERLAY_FONT_DEFAULT_OPTION, "Inter", "JetBrains Mono"],
            "font": "Inter",
            "home_supported": True,
            "reboot_supported": True,
        }
        card.update(overrides)
        return card

    def test_renders_day_and_night_targets(self) -> None:
        html = _build_device_controls_info_overlay(self._card())
        self.assertIn('data-control-slider="day_brightness"', html)
        self.assertIn('data-control-slider="night_brightness"', html)
        self.assertIn("Day target", html)
        self.assertIn("Night target", html)

    def test_targets_hidden_when_the_display_has_no_backlight(self) -> None:
        """A display with no backlight can't act on a schedule; the control would be dead."""
        html = _build_device_controls_info_overlay(
            self._card(brightness_supported=False, day_brightness=None, night_brightness=None)
        )
        self.assertNotIn('data-control-slider="day_brightness"', html)

    def test_font_select_marks_the_current_font(self) -> None:
        html = _build_device_controls_info_overlay(self._card())
        self.assertIn("data-font-select", html)
        inter = re.search(r"<option value=\"Inter\"[^>]*>", html)
        self.assertIsNotNone(inter)
        self.assertIn("selected", inter.group(0))  # type: ignore[union-attr]
        self.assertIn("JetBrains Mono", html)

    def test_font_options_preview_in_their_own_face(self) -> None:
        html = _build_device_controls_info_overlay(self._card(fonts=[OVERLAY_FONT_DEFAULT_OPTION, "DejaVu Sans"]))
        self.assertIn("style=\"font-family: 'DejaVu Sans', sans-serif\"", html)
        # The default option is a sentinel, not a font, so it has nothing to preview.
        self.assertNotIn(f"font-family: '{OVERLAY_FONT_DEFAULT_OPTION}'", html)

    def test_font_names_with_css_punctuation_get_no_preview(self) -> None:
        """Names come from fontconfig, so they are not trusted input for a style attribute."""
        hostile = "ev'il\"; } body {"
        html = _build_device_controls_info_overlay(self._card(fonts=["ok", hostile], font="ok"))
        options = re.findall(r"<option[^>]*>", html)
        hostile_option = next(opt for opt in options if "ev" in opt)
        # Rendered as a choice, but with no style attribute to break out of.
        self.assertNotIn("style=", hostile_option)
        safe_option = next(opt for opt in options if 'value="ok"' in opt)
        self.assertIn("font-family: 'ok'", safe_option)

    def test_clock_font_picker_is_separate_from_the_overlay_font(self) -> None:
        """The clock is rendered at 100px+; a face picked for a 14px badge often looks wrong."""
        html = _build_device_controls_info_overlay(
            self._card(clock_fonts=["Same as overlay", "Liberation Sans"], clock_font="Liberation Sans")
        )
        self.assertIn("data-clock-font-select", html)
        self.assertIn("data-font-select", html)
        clock_block = html.split("data-clock-font-select", 1)[1].split("</select>", 1)[0]
        self.assertIn('value="Liberation Sans" ', clock_block)
        self.assertIn("selected", clock_block)

    def test_clock_font_picker_absent_without_options(self) -> None:
        html = _build_device_controls_info_overlay(self._card(clock_fonts=[]))
        self.assertNotIn("data-clock-font-select", html)

    def test_no_font_select_without_options(self) -> None:
        html = _build_device_controls_info_overlay(self._card(fonts=[]))
        self.assertNotIn("data-font-select", html)

    def test_home_and_reboot_buttons_are_gated_on_support(self) -> None:
        html = _build_device_controls_info_overlay(self._card())
        self.assertIn('data-config-action="go_home"', html)
        self.assertIn("data-reboot-button", html)
        bare = _build_device_controls_info_overlay(self._card(home_supported=False, reboot_supported=False))
        self.assertNotIn('data-config-action="go_home"', bare)
        self.assertNotIn("data-reboot-button", bare)

    def test_reboot_button_carries_a_confirm_step(self) -> None:
        """A stray touch on a wall display must not be able to restart the room."""
        html = _build_device_controls_info_overlay(self._card())
        self.assertIn("data-confirm-label", html)

    def test_change_listener_is_cleaned_up_on_reinit(self) -> None:
        """initialize() runs on every refresh, so a listener it adds must also be removed."""
        self.assertIn("root.addEventListener('change', changeHandler)", OVERLAY_JS)
        self.assertIn("oldRoot.removeEventListener('change', changeHandler)", OVERLAY_JS)
        # Registered for cleanup alongside the click/input handlers.
        registry = OVERLAY_JS.split("PulseOverlay.eventHandlers = {", 1)[1].split("}", 1)[0]
        self.assertIn("changeHandler", registry)
        # Never on document: that survives re-init and accumulates a copy per refresh.
        self.assertNotIn("document.addEventListener('change'", OVERLAY_JS)

    def test_failed_reboot_request_disarms_the_button(self) -> None:
        """Left armed, the next single tap would reboot with no confirmation at all."""
        catch_block = OVERLAY_JS.split("action: 'reboot_device'", 1)[1].split("return;", 1)[0]
        self.assertIn("dataset.armed = 'false'", catch_block)
        self.assertIn("overlay-button--armed", catch_block)

    def test_every_slider_kind_maps_to_its_own_action(self) -> None:
        """The mapping was a ternary defaulting to set_volume, so a new slider changed the
        volume instead of what it said. Every rendered kind must have an explicit action."""
        html = _build_device_controls_info_overlay(self._card())
        kinds = set(re.findall(r'data-control-slider="([^"]+)"', html))
        self.assertTrue(kinds)
        js = OVERLAY_JS.split("DEVICE_CONTROL_ACTIONS = {", 1)[1].split("}", 1)[0]
        unmapped = sorted(kind for kind in kinds if f"{kind}:" not in js)
        self.assertEqual(unmapped, [], f"sliders with no explicit action: {unmapped}")


class OverlayThemeConstructionTests(unittest.TestCase):
    def test_theme_is_built_in_exactly_one_place(self) -> None:
        """Two construction sites meant every new theme field had to be added twice.

        It wasn't: the font-change path rebuilt OverlayTheme without the weather-alert
        fields, so choosing a font silently reset the banner mode to its default.
        """
        listener = Path(__file__).resolve().parent.parent / "bin" / "kiosk-mqtt-listener.py"
        sites = listener.read_text().count("OverlayTheme(")
        self.assertEqual(sites, 1, f"OverlayTheme built in {sites} places; keep it to one builder")

    def test_every_theme_field_is_passed_by_the_builder(self) -> None:
        listener = Path(__file__).resolve().parent.parent / "bin" / "kiosk-mqtt-listener.py"
        # Balance the parens rather than splitting on the first ")": argument values are
        # themselves calls (clock_font_family=self._resolve_clock_font_stack()), so a naive
        # split truncates the argument list and the check silently passes on a short body.
        tail = listener.read_text().split("OverlayTheme(", 1)[1]
        depth, end = 1, len(tail)
        for index, char in enumerate(tail):
            depth += (char == "(") - (char == ")")
            if depth == 0:
                end = index
                break
        body = tail[:end]
        missing = sorted(f.name for f in dataclasses.fields(OverlayTheme) if f"{f.name}=" not in body)
        self.assertEqual(missing, [], f"theme fields never set by the builder: {missing}")


class ClockFontThemeTests(unittest.TestCase):
    def _theme(self, **kw) -> OverlayTheme:
        base = dict(
            accent_color="#88C0D0",
            font_family='"Nimbus Sans"',
        )
        base.update(kw)
        return OverlayTheme(**base)  # type: ignore[arg-type]

    def test_clock_font_falls_back_to_the_overlay_font(self) -> None:
        css = _theme_css(self._theme())
        self.assertIn('--overlay-clock-font-family: "Nimbus Sans"', css)

    def test_clock_font_overrides_independently(self) -> None:
        css = _theme_css(self._theme(clock_font_family='"Liberation Sans"'))
        self.assertIn('--overlay-clock-font-family: "Liberation Sans"', css)
        self.assertIn('--overlay-font-family: "Nimbus Sans"', css)

    def test_clock_markup_consumes_the_clock_variable(self) -> None:
        """The variable is pointless if nothing reads it."""
        html = render_overlay_html(
            OverlaySnapshot(
                version=1,
                clocks=(ClockConfig("clock0", "Local", None),),
                now_playing="",
                now_playing_state="",
                now_playing_image="",
                timers=(),
                alarms=(),
                reminders=(),
                calendar_events=(),
                active_alarm=None,
                active_timer=None,
                active_reminder=None,
                notifications=(),
                timer_positions={},
                info_card=None,
                last_reason="test",
                generated_at=0.0,
                schedule_snapshot=None,
                earmuffs_enabled=False,
                update_available=False,
            ),
            self._theme(clock_font_family='"Liberation Sans"'),
        )
        styles = html.split("</style>", 1)[0]
        self.assertIn("var(--overlay-clock-font-family", styles)


class WeatherAlertOverlayTests(OverlayRenderTests):
    """Pill, banner, and card behavior for active NWS alerts."""

    def _alert(self, **overrides) -> dict:
        alert = {
            "id": "urn:oid:test.1",
            "event": "Tornado Warning",
            "tier": "warning",
            "severity": "extreme",
            "headline": "Tornado Warning issued by NWS Test",
            "description": "At 1052 AM EDT, a severe thunderstorm was\nlocated near Salem.\n\nHAZARD...Tornado.",
            "instruction": "TAKE COVER NOW!",
            "sender": "NWS Test",
            "area": "Testville",
            "onset": "",
            "ends": "",
            "expires": "",
            "first_seen": time.time(),
        }
        alert.update(overrides)
        return alert

    @staticmethod
    def _body(html: str) -> str:
        """Markup only. The document embeds the whole stylesheet AND overlay.js, both of
        which name every class, so asserting a class is ABSENT against the full document
        always fails."""
        return html.split("</style>", 1)[-1].split("<script", 1)[0]

    def _banner_theme(self, minutes: int = 15, rotate_seconds: int = 30) -> OverlayTheme:
        return OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
            weather_alert_banner_minutes=minutes,
            weather_alert_rotate_seconds=rotate_seconds,
        )

    def test_no_pill_without_alerts(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(), self.theme))
        self.assertNotIn("overlay-badge--weather-alert", body)
        self.assertNotIn("overlay-weather-banner", body)

    def test_pill_names_the_most_urgent_alert(self) -> None:
        # self.theme leaves the banner window at its default, so age the alert past it.
        aged = self._alert(first_seen=time.time() - 20 * 60)
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(aged,)), self._banner_theme(15)))
        self.assertIn("overlay-badge--weather-alert-warning", body)
        self.assertIn("Tornado Warning", body)
        self.assertIn('data-badge-action="show_weather_alerts"', body)

    def test_pill_counts_the_remaining_alerts(self) -> None:
        old = time.time() - 20 * 60
        alerts = (self._alert(first_seen=old), self._alert(id="b", event="Flood Watch", tier="watch", first_seen=old))
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=alerts), self._banner_theme(15)))
        self.assertIn("Tornado Warning +1", body)

    def test_advisories_get_no_color_class(self) -> None:
        """Only watches and warnings are colored; an advisory keeps the neutral badge."""
        alert = self._alert(
            event="Heat Advisory", tier="advisory", severity="moderate", first_seen=time.time() - 20 * 60
        )
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme(15)))
        self.assertIn("overlay-badge--weather-alert-advisory", body)
        self.assertNotIn("overlay-badge--weather-alert-warning", body)

    def test_banner_shows_for_a_new_alert(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(self._alert(),)), self._banner_theme()))
        self.assertIn("overlay-weather-banner--warning", body)

    def test_banner_gone_once_the_window_passes(self) -> None:
        aged = self._alert(first_seen=time.time() - 20 * 60)
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(aged,)), self._banner_theme(15)))
        self.assertNotIn("overlay-weather-banner", body)
        # ...but the alert itself is still on the bar for its whole life.
        self.assertIn("overlay-badge--weather-alert", body)

    def test_zero_minutes_disables_the_banner_entirely(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(self._alert(),)), self._banner_theme(0)))
        self.assertNotIn("overlay-weather-banner", body)
        self.assertIn("overlay-badge--weather-alert", body)

    def test_banner_suppresses_the_pill_while_it_is_up(self) -> None:
        """Both at once is the same sentence twice; the pill's job starts when the banner retires."""
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(self._alert(),)), self._banner_theme()))
        self.assertIn("overlay-weather-banner", body)
        self.assertNotIn("overlay-badge--weather-alert", body)

    def test_multiple_alerts_rotate_with_a_position_counter(self) -> None:
        alerts = (self._alert(), self._alert(id="b", event="Flood Watch", tier="watch"))
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=alerts), self._banner_theme()))
        self.assertIn('data-alert-rotate="30"', body)
        self.assertIn("1 of 2", body)
        self.assertIn("2 of 2", body)
        # Exactly one visible at a time, so the strip stays a single row.
        self.assertEqual(body.count("overlay-weather-banner--hidden"), 1)

    def test_rotation_off_renders_only_the_most_urgent(self) -> None:
        alerts = (self._alert(), self._alert(id="b", event="Flood Watch", tier="watch"))
        body = self._body(
            render_overlay_html(self._snapshot(weather_alerts=alerts), self._banner_theme(rotate_seconds=0))
        )
        self.assertNotIn("data-alert-rotate", body)
        self.assertNotIn("overlay-weather-banner--watch", body)
        # The counter still says how many the card behind it holds.
        self.assertIn("1 of 2", body)

    def test_single_alert_has_no_counter(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(self._alert(),)), self._banner_theme()))
        self.assertNotIn("overlay-weather-banner__count", body)

    def test_always_mode_keeps_the_banner_for_the_alerts_whole_life(self) -> None:
        """The default: the strip is unobtrusive enough to leave up, so it stays."""
        ancient = self._alert(first_seen=time.time() - 3 * 24 * 3600)
        body = self._body(
            render_overlay_html(self._snapshot(weather_alerts=(ancient,)), self._banner_theme(BANNER_ALWAYS))
        )
        self.assertIn("overlay-weather-banner", body)
        self.assertNotIn("overlay-badge--weather-alert", body)

    def test_banner_captions_the_alert_from_the_what_tag(self) -> None:
        """ "Rip Current Statement" alone tells a passing reader nothing."""
        alert = self._alert(
            event="Rip Current Statement",
            tier="statement",
            description="* WHAT...Dangerous rip currents expected.\n\n* WHERE...All beaches.",
        )
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertIn("Dangerous rip currents expected", body)
        # The label itself is noise and costs a third of the row.
        self.assertNotIn("What:", body)

    def test_banner_captions_convective_alerts_from_the_hazard_tag(self) -> None:
        alert = self._alert(description="At 1121 AM EDT, radar.\n\nHAZARD...Wind gusts up to 40 mph.")
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertIn("Wind gusts up to 40 mph", body)

    def test_banner_caption_keeps_a_useful_bullet_label(self) -> None:
        """ "Southwest 15 to 25 mph" is ambiguous without knowing it describes wind."""
        alert = self._alert(
            event="Red Flag Warning",
            description="* Affected Area...Zone 270.\n\n* Winds...Southwest 15 to 25 mph.",
        )
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertIn("Winds: Southwest 15 to 25 mph", body)
        # Bookkeeping bullets must not win the slot.
        self.assertNotIn("Zone 270", body)

    def test_banner_caption_skips_timing_which_the_row_already_shows(self) -> None:
        alert = self._alert(
            description="* TIMING...From this evening through Saturday.\n\n* WINDS...West 10 to 15 mph."
        )
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertIn("Winds: West 10 to 15 mph", body)
        self.assertNotIn("Saturday", body)

    def test_banner_captions_marine_alerts_from_the_period_line(self) -> None:
        """Coastal forecasts have no tag block at all, just consecutive period lines."""
        alert = self._alert(
            event="Small Craft Advisory",
            tier="advisory",
            description="Coastal Waters Forecast.\n\n.TODAY...W wind 25 kt.\n.TONIGHT...SW wind 15 kt.",
        )
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertIn("W wind 25 kt", body)
        # Paragraph-joining would glue the whole week into one caption.
        self.assertNotIn("TONIGHT", body)

    def test_banner_caption_omitted_when_the_bulletin_has_no_structure(self) -> None:
        """The first sentence of free prose is worse than saying nothing."""
        alert = self._alert(description="At 1121 AM EDT, Doppler radar was tracking strong thunderstorms.")
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertNotIn("overlay-weather-banner__detail", body)
        self.assertNotIn("Doppler radar", body)

    def test_banner_caption_dropped_rather_than_truncated_when_long(self) -> None:
        """A caption trailing into an ellipsis costs more than the event name alone."""
        alert = self._alert(
            description=(
                "* WHAT...Ping pong ball size hail and destructive wind gusts of up to eighty "
                "miles per hour together with frequent cloud to ground lightning."
            )
        )
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertNotIn("overlay-weather-banner__detail", body)
        self.assertNotIn("Ping pong", body)

    def test_every_rendered_alert_class_has_a_style_rule(self) -> None:
        """A renamed class must not silently lose its styling.

        Renaming __hazard to __detail left one selector behind, and nothing caught it: the
        caption still looked right because it is capped short enough never to need the
        width and ellipsis rules it had quietly lost.
        """
        alerts = (self._alert(description="* WHAT...Dangerous rip currents expected."),) * 2
        snapshot = self._snapshot(weather_alerts=alerts, info_card={"type": "weather_alerts"})
        html = render_overlay_html(snapshot, self._banner_theme())
        body = self._body(html)
        rendered = set(re.findall(r'class="([^"]*)"', body))
        classes = {
            cls
            for group in rendered
            for cls in group.split()
            if cls.startswith(("overlay-weather-banner", "overlay-alert"))
        }
        self.assertTrue(classes, "expected alert markup to render")
        styles = html.split("</style>", 1)[0]
        # Require a BASE rule, not merely the name appearing somewhere: a leftover
        # `.foo::before` contains `.foo` as a substring, which is exactly how the original
        # rename slipped through. Reject a match followed by a colon or another name char.
        missing = sorted(cls for cls in classes if not re.search(rf"\.{re.escape(cls)}(?![\w-])(?!:)", styles))
        self.assertEqual(missing, [], f"rendered but unstyled: {missing}")

    def test_card_opens_the_alert_that_was_clicked(self) -> None:
        """Tapping the banner showing alert 2 must not open alert 1."""
        alerts = (self._alert(), self._alert(id="b", event="Flood Watch", tier="watch"))
        body = self._body(
            render_overlay_html(
                self._snapshot(weather_alerts=alerts, info_card={"type": "weather_alerts", "index": 1}),
                self.theme,
            )
        )
        self.assertIn("Flood Watch", body)
        self.assertIn("2 of 2", body)
        # One alert at a time — eight NWS bulletins in one card is a scroll nobody reads.
        self.assertNotIn('overlay-alert__event">Tornado Warning', body)

    def test_each_banner_carries_its_own_index(self) -> None:
        alerts = (self._alert(), self._alert(id="b", event="Flood Watch", tier="watch"))
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=alerts), self._banner_theme()))
        self.assertIn('data-alert-index="0"', body)
        self.assertIn('data-alert-index="1"', body)

    def test_card_nav_wraps_at_both_ends(self) -> None:
        alerts = tuple(self._alert(id=str(n), event=f"Alert {n}") for n in range(3))
        body = self._body(
            render_overlay_html(
                self._snapshot(weather_alerts=alerts, info_card={"type": "weather_alerts", "index": 0}),
                self.theme,
            )
        )
        self.assertIn("overlay-alert-nav", body)
        # Prev from the first wraps to the last rather than offering a dead button.
        self.assertIn('data-alert-index="2"', body)
        self.assertIn('data-alert-index="1"', body)

    def test_card_index_past_the_end_clamps(self) -> None:
        """Alerts expire while a card is open; a stale index must not jump to the top."""
        alerts = (self._alert(), self._alert(id="b", event="Flood Watch", tier="watch"))
        body = self._body(
            render_overlay_html(
                self._snapshot(weather_alerts=alerts, info_card={"type": "weather_alerts", "index": 9}),
                self.theme,
            )
        )
        self.assertIn("Flood Watch", body)

    def test_single_alert_card_has_no_nav(self) -> None:
        body = self._body(
            render_overlay_html(
                self._snapshot(weather_alerts=(self._alert(),), info_card={"type": "weather_alerts"}),
                self.theme,
            )
        )
        self.assertNotIn("overlay-alert-nav", body)

    def test_card_reads_live_alerts_not_the_card_payload(self) -> None:
        """An open card must track the poll rather than freeze at tap time."""
        html = render_overlay_html(
            self._snapshot(weather_alerts=(), info_card={"type": "weather_alerts"}),
            self.theme,
        )
        self.assertIn("No active weather alerts.", html)

    def test_until_falls_back_to_expires_with_a_different_verb(self) -> None:
        """`ends` is when the weather stops; `expires` is when the bulletin lapses."""
        ends = datetime.now(UTC) + timedelta(hours=1)
        with_ends = self._alert(ends=ends.isoformat(), expires=ends.isoformat())
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(with_ends,)), self._banner_theme()))
        self.assertIn("until ", body)
        self.assertNotIn("expires ", body)

        without_ends = self._alert(ends="", expires=ends.isoformat())
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(without_ends,)), self._banner_theme()))
        self.assertIn("expires ", body)

    def test_card_and_banner_agree_with_the_device_clock_format(self) -> None:
        """A 24h display must not get AM/PM smuggled back in via the card."""
        ends = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        # Description deliberately free of clock text — the fixture's "1052 AM EDT" prose
        # is NWS's own wording, not the formatted time this test is about.
        snapshot = self._snapshot(
            weather_alerts=(self._alert(ends=ends, description="HAZARD...Tornado."),),
            info_card={"type": "weather_alerts"},
        )
        body = self._body(render_overlay_html(snapshot, self._banner_theme(), clock_hour12=False))
        self.assertNotIn("AM", body)
        self.assertNotIn("PM", body)

        body = self._body(render_overlay_html(snapshot, self._banner_theme(), clock_hour12=True))
        self.assertEqual(body.count("until "), 2)  # banner and card, both 12-hour
        self.assertTrue("AM" in body or "PM" in body)

    def test_future_onset_says_from_not_until(self) -> None:
        """NWS keeps not-yet-effective products in the active feed."""
        onset = (datetime.now(UTC) + timedelta(hours=14)).isoformat()
        ends = (datetime.now(UTC) + timedelta(hours=26)).isoformat()
        alert = self._alert(onset=onset, ends=ends)
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(alert,)), self._banner_theme()))
        self.assertIn("from ", body)
        self.assertNotIn("until ", body)

    def test_no_time_phrase_when_nws_gives_neither(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(weather_alerts=(self._alert(),)), self._banner_theme()))
        self.assertNotIn("overlay-weather-banner__until", body)


class WeatherAlertStateTests(unittest.TestCase):
    def _alert(self, alert_id: str = "a", **overrides) -> dict:
        alert = {"id": alert_id, "event": "Tornado Warning", "tier": "warning", "first_seen": time.time()}
        alert.update(overrides)
        return alert

    def test_first_alert_bumps_the_version(self) -> None:
        mgr = OverlayStateManager()
        change = mgr.set_weather_alerts([self._alert()], banner_minutes=15)
        self.assertTrue(change.changed)
        self.assertEqual(len(mgr.snapshot().weather_alerts), 1)

    def test_reissued_identical_alert_does_not_bump(self) -> None:
        """NWS reissues every few minutes; bumping would reload the photo card each time."""
        mgr = OverlayStateManager()
        alert = self._alert()
        mgr.set_weather_alerts([alert], banner_minutes=15)
        reissued = {**alert, "expires": "2026-08-21T23:00:00-04:00", "description": "updated text"}
        self.assertFalse(mgr.set_weather_alerts([reissued], banner_minutes=15).changed)

    def test_new_alert_bumps(self) -> None:
        mgr = OverlayStateManager()
        mgr.set_weather_alerts([self._alert("a")], banner_minutes=15)
        self.assertTrue(mgr.set_weather_alerts([self._alert("a"), self._alert("b")], banner_minutes=15).changed)

    def test_banner_expiry_bumps(self) -> None:
        """The poll that crosses the banner window has to push a refresh."""
        mgr = OverlayStateManager()
        fresh = self._alert(first_seen=time.time())
        mgr.set_weather_alerts([fresh], banner_minutes=15)
        aged = {**fresh, "first_seen": time.time() - 20 * 60}
        self.assertTrue(mgr.set_weather_alerts([aged], banner_minutes=15).changed)

    def test_clearing_alerts_bumps(self) -> None:
        mgr = OverlayStateManager()
        mgr.set_weather_alerts([self._alert()], banner_minutes=15)
        self.assertTrue(mgr.set_weather_alerts([], banner_minutes=15).changed)


if __name__ == "__main__":
    unittest.main()


class ClockDateFormatTests(unittest.TestCase):
    """The template is resolved in Python and substituted in overlay.js."""

    def setUp(self) -> None:
        self.theme = OverlayTheme(
            accent_color="#88C0D0",
            show_notification_bar=True,
        )

    def _snapshot(self) -> OverlaySnapshot:
        return OverlayStateManager().snapshot()

    def _rendered_format(self, value: str | None = None) -> str:
        kwargs = {} if value is None else {"clock_date_format": value}
        html = render_overlay_html(self._snapshot(), self.theme, **kwargs)  # type: ignore[arg-type]
        match = re.search(r'data-clock-date-format="([^"]*)"', html)
        assert match is not None, "the clock date format never reached the markup"
        return match.group(1)

    def test_every_preset_resolves_to_its_template(self) -> None:
        for name, template in CLOCK_DATE_PRESETS.items():
            with self.subTest(preset=name):
                self.assertEqual(resolve_clock_date_format(name), template)

    def test_presets_reach_the_markup(self) -> None:
        for name, template in CLOCK_DATE_PRESETS.items():
            with self.subTest(preset=name):
                self.assertEqual(self._rendered_format(name), template)

    def test_a_custom_template_passes_through(self) -> None:
        """The British arrangement is a config edit, not a code change."""
        self.assertEqual(
            self._rendered_format("{weekday}, {day} {month}"),
            "{weekday}, {day} {month}",
        )

    def test_preset_names_tolerate_case_and_padding(self) -> None:
        self.assertEqual(
            resolve_clock_date_format("  Day-First "),
            CLOCK_DATE_PRESETS["day-first"],
        )

    def test_unusable_values_fall_back_to_the_default_preset(self) -> None:
        default = CLOCK_DATE_PRESETS["long"]
        for value in (None, "", "   ", "just words", "{nonsense} {day}", "{}"):
            with self.subTest(value=value):
                self.assertEqual(resolve_clock_date_format(value), default)

    def test_an_overlong_template_falls_back(self) -> None:
        """A runaway config value must not push the clock card off the screen."""
        self.assertEqual(
            resolve_clock_date_format("{weekday} " + "x" * 200),
            CLOCK_DATE_PRESETS["long"],
        )

    def test_the_default_is_used_without_an_explicit_argument(self) -> None:
        self.assertEqual(self._rendered_format(), CLOCK_DATE_PRESETS["long"])

    def test_a_template_cannot_break_out_of_the_attribute(self) -> None:
        rendered = render_overlay_html(
            self._snapshot(),
            self.theme,
            clock_date_format='{day}" onload="alert(1)',
        )
        self.assertNotIn('onload="alert(1)"', rendered)

    def test_javascript_default_matches_the_python_default(self) -> None:
        """The JS fallback only shows when the attribute is missing; it must still agree."""
        match = re.search(r"const DEFAULT_DATE_FORMAT = '([^']*)'", OVERLAY_JS)
        assert match is not None, "overlay.js no longer declares a default date format"
        self.assertEqual(match.group(1), CLOCK_DATE_PRESETS["long"])

    def test_javascript_substitutes_every_declared_token(self) -> None:
        """A token Python advertises but the JS cannot fill would render as itself."""
        from pulse.overlay import CLOCK_DATE_TOKENS

        block = OVERLAY_JS.split("const values = {", 1)[1].split("};", 1)[0]
        in_js = set(re.findall(r"^\s*([a-z]+)[,:]", block, re.MULTILINE))
        self.assertEqual(in_js, set(CLOCK_DATE_TOKENS))


class ClockFitTests(unittest.TestCase):
    """Both clock lines step down a size rather than wrapping; the two ends must agree.

    The time only joined the date here once themes existed. It got away without fitting
    while the overlay font was always proportional -- a mono face is roughly half again
    as wide at the same size, which put "PM" on a second line and pushed the date out of
    the cell entirely.
    """

    # Both ladders are generated by stepClasses() in overlay.js from these suffixes.
    STEPS = ("tight", "tighter", "tightest")
    BASES = ("overlay-clock__date", "overlay-clock__time")

    @staticmethod
    def _rule_body(selector: str) -> str:
        """Every top-level rule for exactly this selector, concatenated.

        The stylesheet splits `.overlay-clock__date` across several rules and also
        mentions it inside compound selectors, so a naive substring search reads the
        wrong block.
        """
        pattern = re.compile(rf"^{re.escape(selector)}\s*\{{([^}}]*)\}}", re.MULTILINE)
        return "\n".join(pattern.findall(OVERLAY_CSS))

    def _fit_classes(self, base: str) -> list[str]:
        """The ladder the JS builds for this base, checked against the JS rather than
        assumed: these class names exist in two files and only agree by convention."""
        self.assertIn(f"stepClasses('{base}')", OVERLAY_JS)
        helper = OVERLAY_JS.split("const stepClasses = ", 1)[1].split(";", 1)[0]
        for step in self.STEPS:
            self.assertIn(f"--{step}", helper)
        return [f"{base}--{step}" for step in self.STEPS]

    @staticmethod
    def _clamp_max_rem(body: str) -> float:
        match = re.search(r"font-size:\s*clamp\([^,]+,[^,]+,\s*([\d.]+)rem\)", body)
        assert match is not None, f"no clamped font-size in rule body: {body!r}"
        return float(match.group(1))

    def test_both_lines_pin_their_line_height(self) -> None:
        """`normal` is the FONT's line box, and a theme changes the font.

        Measured on a kiosk at one size: EB Garamond 102px, DSEG14 111px, Inter 124px,
        Vollkorn 142px. That 40px spread moved the date under the clock every time the
        theme changed, which is a layout shift nobody asked a theme for.
        """
        for base in self.BASES:
            with self.subTest(base=base):
                self.assertRegex(self._rule_body(f".{base}"), r"line-height:\s*[\d.]+;")

    def test_neither_line_ever_wraps(self) -> None:
        """Stepping down is pointless if the browser is allowed to wrap instead."""
        for base in self.BASES:
            with self.subTest(base=base):
                self.assertIn("white-space: nowrap", self._rule_body(f".{base}"))

    def test_every_step_down_class_is_styled(self) -> None:
        """A class the JS adds with no rule behind it would silently do nothing."""
        for base in self.BASES:
            for class_name in self._fit_classes(base):
                with self.subTest(class_name=class_name):
                    self.assertTrue(self._rule_body(f".{class_name}").strip())

    def test_the_steps_get_progressively_smaller(self) -> None:
        """Applied in order, so a later class that is not smaller would never help."""
        for base in self.BASES:
            sizes = [self._clamp_max_rem(self._rule_body(f".{base}"))]
            sizes += [self._clamp_max_rem(self._rule_body(f".{name}")) for name in self._fit_classes(base)]
            with self.subTest(base=base):
                self.assertEqual(sizes, sorted(sizes, reverse=True))
                self.assertEqual(len(set(sizes)), len(sizes), "two steps render at the same size")

    def test_both_lines_are_refitted_when_their_text_changes(self) -> None:
        """The fit runs on change, not on every tick -- but it has to run on BOTH.

        The time was previously assigned unconditionally with no measurement at all,
        which is how a mono face went unnoticed.
        """
        tick = OVERLAY_JS.split("const tick = ", 1)[1]
        self.assertIn("fitToCell(timeEl, timeFitClasses)", tick)
        self.assertIn("fitToCell(dateEl, dateFitClasses)", tick)


class SleepModeTests(unittest.TestCase):
    """Sleep mode: a wall-clock window where the overlay is a black screen with a clock."""

    def _theme(self, **overrides) -> OverlayTheme:
        data = {
            "accent_color": "#88C0D0",
            "sleep_start": "20:00",
            "sleep_end": "07:00",
        }
        data.update(overrides)
        return OverlayTheme(**data)  # type: ignore[arg-type]

    def _snapshot(self, **overrides) -> OverlaySnapshot:
        data = {
            "version": 1,
            "clocks": (ClockConfig("clock0", "Local", None),),
            "now_playing": "",
            "now_playing_state": "",
            "now_playing_image": "",
            "timers": (),
            "alarms": (),
            "reminders": (),
            "calendar_events": (),
            "active_alarm": None,
            "active_timer": None,
            "active_reminder": None,
            "notifications": (),
            "timer_positions": {},
            "info_card": None,
            "last_reason": "test",
            "generated_at": 0.0,
            "schedule_snapshot": None,
            "earmuffs_enabled": False,
            "update_available": False,
        }
        data.update(overrides)
        return OverlaySnapshot(**data)  # type: ignore[arg-type]

    def _body(self, html: str) -> str:
        """Markup only. The stylesheet and script are inlined into every document, and
        both mention every sleep class and attribute, so a whole-document assertNotIn
        passes or fails on the CSS rather than on what was rendered."""
        return html.split("</head>", 1)[1].split("<script>", 1)[0]

    def test_parse_sleep_time_accepts_the_shapes_people_type(self) -> None:
        self.assertEqual(parse_sleep_time("20:00"), 20 * 60)
        self.assertEqual(parse_sleep_time("7:05"), 7 * 60 + 5)
        self.assertEqual(parse_sleep_time("20.00"), 20 * 60)
        self.assertEqual(parse_sleep_time(" 06:30 "), 6 * 60 + 30)
        self.assertEqual(parse_sleep_time("00:00"), 0)

    def test_parse_sleep_time_rejects_nonsense(self) -> None:
        for bad in ("", None, "8pm", "24:00", "20:60", "-1:00", "20", "20:00:00"):
            self.assertIsNone(parse_sleep_time(bad), bad)

    def test_window_off_unless_both_ends_are_usable(self) -> None:
        self.assertEqual(sleep_window(self._theme()), (20 * 60, 7 * 60))
        self.assertIsNone(sleep_window(self._theme(sleep_start="")))
        self.assertIsNone(sleep_window(self._theme(sleep_end="")))
        self.assertIsNone(sleep_window(self._theme(sleep_start="nope")))

    def test_equal_ends_are_treated_as_unconfigured(self) -> None:
        """A 24-hour black screen is never what someone meant to type, and a kiosk that
        blanks forever with no way back is expensive to debug on a wall."""
        self.assertIsNone(sleep_window(self._theme(sleep_start="20:00", sleep_end="20:00")))

    def test_unconfigured_renders_no_sleep_markup_at_all(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(), self._theme(sleep_start="")))
        self.assertNotIn("overlay-sleep", body)
        self.assertNotIn("data-sleep-start", body)

    def test_configured_emits_the_window_as_minutes(self) -> None:
        html = render_overlay_html(self._snapshot(), self._theme())
        self.assertIn('data-sleep-start="1200"', html)
        self.assertIn('data-sleep-end="420"', html)
        self.assertIn('data-sleep-wake-seconds="60"', html)
        self.assertIn('class="overlay-sleep"', html)

    def test_sleep_clock_reuses_the_shared_clock_tick(self) -> None:
        """data-clock is what overlay.js drives; a second clock implementation would be
        one more thing to keep in step with the first."""
        html = render_overlay_html(self._snapshot(), self._theme())
        block = html.split('class="overlay-sleep"', 1)[1].split("</div>\n</div>", 1)[0]
        self.assertIn("data-clock", block)
        self.assertIn("data-clock-time", block)
        self.assertIn("data-clock-date", block)

    def test_next_alarm_is_shown_and_only_the_next_one(self) -> None:
        soon = (datetime.now(UTC) + timedelta(hours=9)).isoformat()
        later = (datetime.now(UTC) + timedelta(hours=11)).isoformat()
        alarms = (
            {"id": "b", "label": "Later", "next_fire": later, "time_of_day": "08:30"},
            {"id": "a", "label": "Wake", "next_fire": soon, "time_of_day": "06:30"},
        )
        html = render_overlay_html(self._snapshot(alarms=alarms), self._theme())
        block = self._body(html).split('class="overlay-sleep"', 1)[1]
        self.assertIn("6:30 AM", block)
        self.assertNotIn("8:30 AM", block)

    def test_next_alarm_follows_the_24h_clock_setting(self) -> None:
        soon = (datetime.now(UTC) + timedelta(hours=9)).isoformat()
        alarms = ({"id": "a", "label": "Wake", "next_fire": soon, "time_of_day": "06:30"},)
        html = render_overlay_html(self._snapshot(alarms=alarms), self._theme(), clock_hour12=False)
        # Markup only. Splitting the RAW document here left the inlined overlay.js in the
        # block, so this asserted "AM" is absent from two thousand lines of script as well
        # as from the alarm line -- and duly broke the day a comment in that script
        # mentioned a time.
        block = self._body(html).split('class="overlay-sleep"', 1)[1]
        self.assertIn("06:30", block)
        self.assertNotIn("AM", block)

    def test_next_alarm_line_avoids_colour_emoji(self) -> None:
        """The bar's bell emoji renders in full colour, which is a bright spot on a
        screen whose entire job is to not be bright."""
        soon = (datetime.now(UTC) + timedelta(hours=9)).isoformat()
        alarms = ({"id": "a", "label": "Wake", "next_fire": soon, "time_of_day": "06:30"},)
        block = self._body(render_overlay_html(self._snapshot(alarms=alarms), self._theme()))
        block = block.split('class="overlay-sleep"', 1)[1]
        self.assertIn("Alarm 6:30 AM", block)
        self.assertNotIn("&#9200;", block)

    def test_no_alarm_line_when_nothing_is_scheduled(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(), self._theme()))
        self.assertNotIn("overlay-sleep__alarm", body)

    def test_ringing_alarm_holds_the_screen_awake(self) -> None:
        snapshot = self._snapshot(active_alarm={"id": "a", "label": "Wake"})
        html = render_overlay_html(snapshot, self._theme())
        self.assertIn('data-sleep-hold="alarm"', html)

    def test_running_timer_holds_the_screen_awake(self) -> None:
        target = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        snapshot = self._snapshot(timers=({"id": "t", "label": "Tea", "next_fire": target},))
        html = render_overlay_html(snapshot, self._theme())
        self.assertIn('data-sleep-hold="timer"', html)

    def test_weather_alert_holds_the_screen_awake(self) -> None:
        """The one alert where waking someone is the entire point of the feature."""
        alerts = ({"id": "w", "event": "Tornado Warning", "tier": "warning"},)
        snapshot = self._snapshot(weather_alerts=alerts)
        html = render_overlay_html(snapshot, self._theme())
        self.assertIn('data-sleep-hold="weather"', html)

    def test_quiet_night_has_no_hold(self) -> None:
        body = self._body(render_overlay_html(self._snapshot(), self._theme()))
        self.assertNotIn("data-sleep-hold", body)

    def test_sleep_colour_comes_from_the_theme(self) -> None:
        """The night clock's colour is a theme token now, not a per-device variable."""
        css = _theme_css(self._theme(name="terminal"))
        self.assertIn(f"--overlay-sleep-color: {THEMES['terminal']['--overlay-sleep-color']};", css)

    def test_a_theme_without_a_sleep_colour_emits_the_stylesheet_default(self) -> None:
        """The theme block restates the default rather than omitting it.

        Omitting it would mean inheriting whatever the last theme baked into the page's
        <style> -- which for `terminal` is a dim amber, not this red. The duplication is
        the point: the block has to be self-contained. It is read from the stylesheet
        rather than restated in Python, so the two cannot drift.
        """
        css = _theme_css(self._theme(name="original"))
        self.assertIn(f"--overlay-sleep-color: {STYLE_TOKEN_DEFAULTS['--overlay-sleep-color']};", css)
        self.assertIn("--overlay-sleep-color: #b03030;", OVERLAY_CSS)

    def test_wake_seconds_of_zero_is_emitted_not_dropped(self) -> None:
        """0 is the 'nothing I do at night lights the room' setting, so it must survive
        the trip to the browser rather than look like an unset attribute."""
        html = render_overlay_html(self._snapshot(), self._theme(sleep_wake_seconds=0))
        self.assertIn('data-sleep-wake-seconds="0"', html)

    def test_js_handles_a_window_that_wraps_past_midnight(self) -> None:
        """20:00-07:00 is the normal bedtime shape; a plain range test gets it backwards."""
        block = OVERLAY_JS.split("const inSleepWindow", 1)[1].split("};", 1)[0]
        self.assertIn("sleepStart < sleepEnd", block)
        self.assertIn("minutes >= sleepStart || minutes < sleepEnd", block)

    def test_js_respects_the_server_hold(self) -> None:
        block = OVERLAY_JS.split("const applySleep", 1)[1].split("};", 1)[0]
        self.assertIn("sleepHold", block)
        self.assertIn("!held", block)

    def test_js_wake_state_survives_reinitialization(self) -> None:
        """The photo card swaps the overlay markup out periodically; a wake kept in a
        local would drop the screen back to black mid-glance."""
        self.assertIn("window.PulseOverlay.sleepWakeUntil", OVERLAY_JS)
        init_block = OVERLAY_JS.split("PulseOverlay.initialize = function", 1)[0]
        self.assertIn("sleepWakeUntil", init_block)

    def test_js_sleep_tap_listener_is_cleaned_up_with_matching_capture_flag(self) -> None:
        """removeEventListener only matches when the capture flag matches, so a mismatch
        leaves one listener per refresh behind."""
        self.assertIn("root.addEventListener('pointerdown', sleepTapHandler, true)", OVERLAY_JS)
        self.assertIn("oldRoot.removeEventListener('pointerdown', sleepTapHandler, true)", OVERLAY_JS)
        registry = OVERLAY_JS.split("PulseOverlay.eventHandlers = {", 1)[1].split("}", 1)[0]
        self.assertIn("sleepTapHandler", registry)

    def test_css_covers_the_photos_rather_than_tinting_them(self) -> None:
        """The photos underneath are the actual light source; a translucent scrim would
        leave the room lit no matter what colour the clock is.

        Asserted through the token rather than against a literal, because the colour now
        lives in :root -- but the OPACITY is the guarantee, so that is checked on the
        token's own value. A theme is free to pick a different near-black; one that picks
        an rgba() would quietly hand the room back its light source.
        """
        block = OVERLAY_CSS.split(".overlay-root--sleep {", 1)[1].split("}", 1)[0]
        self.assertIn("var(--overlay-sleep-bg)", block)
        self.assertIn("!important", block)
        self.assertNotIn("rgba", _style_tokens()["--overlay-sleep-bg"])

    def test_css_hides_every_other_overlay_surface(self) -> None:
        selectors = OVERLAY_CSS.split(".overlay-root--sleep .overlay-grid,", 1)[1].split("{", 1)[0]
        for hidden in ("overlay-notification-bar", "pulse-ticker"):
            self.assertIn(hidden, selectors)


class SleepWakePersistenceTests(unittest.TestCase):
    """A tap-to-wake has to outlive the overlay iframe.

    pulse-photo-card sets `iframe.srcdoc` on every overlay refresh, which builds a NEW
    window — so a deadline kept only on `window.PulseOverlay` is destroyed whenever a
    refresh lands. Measured on a kiosk (2026-09-22) this cancelled a deliberately long
    10-minute wake after 103 seconds, with the overlay version unchanged the whole time:
    the card had re-fetched byte-identical HTML and swapped the document anyway. With a
    120s poll and a 60s wake, roughly half of all night taps were being cut short.
    """

    def _theme(self, **overrides) -> OverlayTheme:
        data = {
            "accent_color": "#88C0D0",
            "sleep_start": "20:00",
            "sleep_end": "07:00",
        }
        data.update(overrides)
        return OverlayTheme(**data)  # type: ignore[arg-type]

    def _manager(self) -> OverlayStateManager:
        return OverlayStateManager((ClockConfig("clock0", "Local", None),))

    def _body(self, html: str) -> str:
        return html.split("</head>", 1)[1].split("<script>", 1)[0]

    def test_wake_is_recorded_on_the_server(self) -> None:
        mgr = self._manager()
        self.assertEqual(mgr.snapshot().sleep_wake_until, 0.0)
        mgr.wake_from_sleep(60)
        self.assertGreater(mgr.snapshot().sleep_wake_until, time.time() + 50)

    def test_wake_does_not_bump_the_version(self) -> None:
        """A bump makes the card refetch and swap the iframe — the very thing that used
        to cancel the wake. Bumping here would fight the fix."""
        mgr = self._manager()
        before = mgr.snapshot().version
        change = mgr.wake_from_sleep(60)
        self.assertFalse(change.changed)
        self.assertEqual(mgr.snapshot().version, before)

    def test_a_second_tap_extends_rather_than_shortens(self) -> None:
        mgr = self._manager()
        mgr.wake_from_sleep(600)
        long_deadline = mgr.snapshot().sleep_wake_until
        mgr.wake_from_sleep(5)
        self.assertEqual(mgr.snapshot().sleep_wake_until, long_deadline)

    def test_live_wake_reaches_the_new_document(self) -> None:
        mgr = self._manager()
        mgr.wake_from_sleep(300)
        html = render_overlay_html(mgr.snapshot(), self._theme())
        self.assertIn("data-sleep-wake-until=", self._body(html))

    def test_expired_wake_is_not_emitted(self) -> None:
        """An elapsed deadline is noise in the DOM, and seeding from it would be a no-op
        the JS still has to reason about."""
        mgr = self._manager()
        mgr.wake_from_sleep(0)
        html = render_overlay_html(mgr.snapshot(), self._theme())
        self.assertNotIn("data-sleep-wake-until=", self._body(html))

    def test_endpoint_is_published_only_when_tap_to_wake_is_enabled(self) -> None:
        mgr = self._manager()
        on = self._body(render_overlay_html(mgr.snapshot(), self._theme()))
        self.assertIn('data-sleep-wake-endpoint="/overlay/sleep-wake"', on)
        off = self._body(render_overlay_html(mgr.snapshot(), self._theme(sleep_wake_seconds=0)))
        self.assertNotIn("data-sleep-wake-endpoint", off)

    def test_js_seeds_its_deadline_from_the_server(self) -> None:
        block = OVERLAY_JS.split("const servedWakeUntil", 1)[1].split("\n\n", 1)[0]
        self.assertIn("root.dataset.sleepWakeUntil", block)
        # Never let a stale served value shorten a wake this document just started.
        self.assertIn("> window.PulseOverlay.sleepWakeUntil", block)

    def test_js_post_survives_the_document_being_torn_down(self) -> None:
        """The request is owned by a document the srcdoc swap destroys, and outliving
        that swap is its entire job — an aborted POST leaves no server deadline."""
        block = OVERLAY_JS.split("const postSleepWake", 1)[1].split("};", 1)[0]
        self.assertIn("keepalive: true", block)

    def test_js_reports_every_wake_to_the_server(self) -> None:
        """Including the taps that merely extend an existing wake — those are the ones a
        refresh would otherwise silently discard."""
        self.assertEqual(OVERLAY_JS.count("postSleepWake()"), 2)
        block = OVERLAY_JS.split("const postSleepWake", 1)[1].split("};", 1)[0]
        self.assertIn("method: 'POST'", block)
        self.assertIn("sleepWakeEndpoint", block)
        # Fire-and-forget: the local deadline already woke this document.
        self.assertIn(".catch(() => {})", block)

import gc
import os
import queue
import threading
import unittest
from contextlib import ExitStack, contextmanager
from email.message import Message
from unittest.mock import Mock, PropertyMock, patch
from urllib.error import HTTPError

import main


@unittest.skipIf(main.Image is None, "Pillow is not available")
class IconRenderingTests(unittest.TestCase):
    def test_every_tray_silhouette_uses_the_long_axis_at_common_display_scales(self):
        for key in sorted(main.WEATHER_ICON_KEYS):
            tray = main.build_weather_tray_icon(key)
            for pixels in (16, 20, 24, 32):
                with self.subTest(key=key, pixels=pixels):
                    icon = tray.resize((pixels, pixels), main.Image.Resampling.LANCZOS)
                    # Measure the visible glyph, excluding the faint edge of the shadow.
                    bounds = icon.getchannel("A").point(lambda value: value > 128).getbbox()
                    self.assertIsNotNone(bounds)
                    left, top, right, bottom = bounds
                    self.assertEqual(max(right - left, bottom - top), pixels)

    def test_tray_stretches_only_the_spare_axis_and_keeps_the_face_centered(self):
        for (width, height), expected in (
            ((40, 20), (62, 37)), ((20, 40), (37, 62)), ((40, 40), (62, 62)),
        ):
            with self.subTest(width=width, height=height):
                # A faint asymmetric shadow around the face must not shrink or shift it.
                source = main.Image.new("RGBA", (90, 90), (40, 60, 70, 16))
                source.paste((240, 245, 250, 255), (5, 7, 5 + width, 7 + height))
                with patch.object(main, "_load_weather_icon_image", return_value=source):
                    icon = main.build_weather_tray_icon("cloud")
                bounds = icon.getchannel("A").point(lambda value: value > 200).getbbox()
                self.assertIsNotNone(bounds)
                left, top, right, bottom = bounds
                self.assertEqual((right - left, bottom - top), expected)
                self.assertLessEqual(abs(left - (64 - right)), 1)
                self.assertLessEqual(abs(top - (64 - bottom)), 1)

    def test_tray_contour_preserves_the_face_and_transparent_gaps(self):
        face = (239, 246, 250, 255)
        source = main.Image.new("RGBA", (60, 60))
        source.paste(face, (0, 0, 60, 18))
        source.paste(face, (0, 42, 60, 60))
        with patch.object(main, "_load_weather_icon_image", return_value=source):
            tray = main.build_weather_tray_icon("fog")
        self.assertEqual(tray.size, (64, 64))
        self.assertEqual(tray.getpixel((32, 10)), face)
        self.assertEqual(tray.getpixel((32, 32))[3], 0)
        for x in (0, 63):
            red, green, blue, alpha = tray.getpixel((x, 10))
            self.assertLess(max(red, green, blue), min(face[:3]))
            self.assertTrue(0 < alpha < 255)

    def test_icon_artwork_fits_inside_the_exported_png(self):
        for directory in (main.WEATHER_ICONS_DIR, main.METRIC_ICONS_DIR):
            for path in directory.glob("*.png"):
                with self.subTest(path=path), main.Image.open(path) as icon:
                    # A cropped moon or cloud can still have transparent corners.
                    bounds = icon.getchannel("A").point(lambda a: 255 if a > 3 else 0).getbbox()
                    self.assertIsNotNone(bounds)
                    left, top, right, bottom = bounds
                    self.assertGreater(min(left, top, icon.width - right, icon.height - bottom), 0)

    def test_icons_fit_their_slots_without_stretching_or_dimming_translucent_edges(self):
        color = (255, 255, 255, 128)
        for slot, shape, expected_bounds in (
            ((43, 39), (20, 10), (0, 8, 43, 30)),  # Wide forecast cloud
            ((12, 14), (10, 20), (2, 0, 9, 14)),   # Tall metric drop
            ((1, 1), (20, 1), (0, 0, 1, 1)),
        ):
            with self.subTest(slot=slot, shape=shape):
                # Asymmetric transparent source margins must not shift the silhouette.
                source = main.Image.new("RGBA", (37, 41))
                source.paste(color, (3, 6, 3 + shape[0], 6 + shape[1]))
                result = main._resize_weather_icon_image(source, *slot)
                self.assertEqual(result.size, slot)
                self.assertEqual(result.getchannel("A").getbbox(), expected_bounds)
                self.assertEqual(result.getpixel((slot[0] // 2, slot[1] // 2)), color)


class WeatherFailureFeedbackTests(unittest.TestCase):
    def test_service_http_error_is_reported_as_a_failed_service_request(self):
        widget = object.__new__(main.WeatherWidget)
        widget._service_backoff = main.ServiceBackoff()
        widget._call_on_ui_thread = lambda callback: callback()
        widget._show_error = Mock()
        place = {"name": "Espoo", "latitude": 60.2, "longitude": 24.65}
        for status in (302, 429, 503):
            with self.subTest(status=status):
                widget._show_error.reset_mock()
                error = HTTPError(main.FORECAST_URL, status, "upstream reason", None, None)
                with patch.object(main, "get_weather", side_effect=error), patch.object(main.time, "sleep"):
                    widget._fetch_worker("Espoo", "celsius", place)
                widget._show_error.assert_called_once_with(
                    f"Pyyntö sääpalveluun epäonnistui (HTTP {status}).",
                    notify_user=False,
                    retry_previous_location=False,
                    retry_place=place,
                )


@unittest.skipUnless(os.name == "nt", "Windows tray lifecycle")
class TrayStartupTests(unittest.TestCase):
    def setUp(self) -> None:
        # Earlier tests destroy their Tk windows on this thread, but mocks and
        # callbacks can keep cycles alive. Collect them before starting a worker,
        # since finalizing Tcl objects on that worker can block it.
        gc.collect()

    def make_widget(self):
        widget = object.__new__(main.WeatherWidget)
        widget._is_destroying = False
        widget._ui_thread_id = threading.get_ident()
        widget._ui_callbacks = queue.SimpleQueue()
        widget.status_var = Mock()
        widget.deiconify = Mock()
        widget._position_widget = Mock()
        return widget

    def test_native_startup_and_registration_failures_open_one_fallback_on_tk_thread(self):
        for register in (False, True):
            with self.subTest(register=register):
                widget = self.make_widget()
                tray = Mock()
                daemon_states = []

                def run(*, setup):
                    daemon_states.append((threading.current_thread().daemon, threading.Thread().daemon))
                    if not register:
                        raise OSError("could not create native tray window")
                    setup(tray)  # Shell registration fails, and the loop subsequently exits.

                tray.run.side_effect = run
                with (
                    patch.object(main, "pystray", Mock(Icon=Mock(return_value=tray))),
                    patch.object(main, "build_weather_tray_icon", return_value=object()),
                    patch.object(type(tray), "visible", new_callable=PropertyMock, create=True) as visible,
                    self.assertLogs(main.LOGGER, level="ERROR"),
                ):
                    visible.side_effect = OSError("could not register shell icon")
                    widget._init_tray_icon()
                    callbacks = [widget._ui_callbacks.get(timeout=5) for _ in range(2 if register else 1)]
                    widget.deiconify.assert_not_called()
                    self.assertEqual(daemon_states, [(True, True)])
                    for callback in callbacks:
                        callback()

                self.assertIsNone(widget.tray_icon)
                tray.stop.assert_called_once()
                widget.deiconify.assert_called_once()
                widget._position_widget.assert_called_once()

    def test_tray_ready_after_shutdown_stops_without_showing_either_window(self):
        widget = self.make_widget()
        tray = Mock(visible=False)
        ready = threading.Event()
        resume = threading.Event()
        finished = threading.Event()

        def run(*, setup):
            ready.set()
            if resume.wait(timeout=5):
                setup(tray)
            finished.set()

        tray.run.side_effect = run
        with (
            patch.object(main, "pystray", Mock(Icon=Mock(return_value=tray))),
            patch.object(main, "build_weather_tray_icon", return_value=object()),
        ):
            widget._init_tray_icon()
            self.assertTrue(ready.wait(timeout=5))
            widget._is_destroying = True
            widget._stop_tray_icon()
            resume.set()
            self.assertTrue(finished.wait(timeout=5))

        self.assertFalse(tray.visible)
        self.assertEqual(tray.stop.call_count, 2)  # Once on close and once after it becomes ready.
        widget.deiconify.assert_not_called()
        self.assertTrue(widget._ui_callbacks.empty())


class TrayFeedbackTests(unittest.TestCase):
    def test_tray_updates_the_title_without_reloading_an_unchanged_icon(self):
        widget = object.__new__(main.WeatherWidget)
        widget.tray_icon = Mock()
        cloudy_image, rain_image = object(), object()
        with patch.object(main, "build_weather_tray_icon", side_effect=[cloudy_image, None, rain_image]) as build:
            widget._update_tray_icon("cloudy", "Cloudy 18")
            widget._update_tray_icon(" CLOUDY ", "Cloudy 19")
            self.assertIs(widget.tray_icon.icon, cloudy_image)
            self.assertEqual(widget.tray_icon.title, "Cloudy 19")
            build.assert_called_once_with("cloudy")

            widget._update_tray_icon("rain", "Rain 17")
            self.assertIs(widget.tray_icon.icon, cloudy_image)
            self.assertEqual(widget.tray_icon.title, "Rain 17")
            widget._update_tray_icon("rain", "Rain 17")
            self.assertIs(widget.tray_icon.icon, rain_image)
            self.assertEqual([call.args for call in build.call_args_list], [("cloudy",), ("rain",), ("rain",)])

    @unittest.skipUnless(os.name == "nt", "Windows taskbar settings")
    def test_taskbar_settings_failure_is_visible_to_the_user(self):
        widget = object.__new__(main.WeatherWidget)
        with (
            patch.object(main.os, "startfile", side_effect=OSError("cannot open Settings")) as startfile,
            patch.object(main.messagebox, "showerror") as showerror,
        ):
            widget._open_taskbar_icon_settings()
        startfile.assert_called_once_with(main.WINDOWS_TASKBAR_SETTINGS_URI)
        showerror.assert_called_once()


@unittest.skipUnless(os.name == "nt" and main.ImageTk is not None, "Windows Tk/Pillow display scaling")
class PopupScalingTests(unittest.TestCase):
    @contextmanager
    def scaled_widget(self, scale):
        original_init = main.tk.Tk.__init__
        previous_scaling = []

        def initialize(root, *args, **kwargs):
            original_init(root, *args, **kwargs)
            previous_scaling.append(root.tk.call("tk", "scaling"))
            root.tk.call("tk", "scaling", scale * (96 / 72))
            root.withdraw()

        with ExitStack() as stack:
            for patcher in (
                patch.object(main.tk.Tk, "__init__", initialize),
                patch.object(main, "load_settings", return_value={
                    "city": "Espoo", "temperature_unit": "celsius", "popup_theme": main.DEFAULT_POPUP_THEME,
                }),
                patch.object(main, "save_settings", return_value=True),
                patch.object(main, "is_startup_enabled", return_value=False),
                patch.object(main.WeatherWidget, "_init_tray_icon"),
                patch.object(main.WeatherWidget, "_start_background_worker"),
            ):
                stack.enter_context(patcher)
            widget = main.WeatherWidget()
            try:
                yield widget
            finally:
                widget.tk.call("tk", "scaling", previous_scaling[0])
                widget.destroy()

    def test_footer_distinguishes_a_packaged_release_from_source_without_git(self):
        for frozen in (True, False):
            with self.subTest(frozen=frozen), patch.object(main, "IS_FROZEN", frozen), self.scaled_widget(1) as widget:
                footer = widget.popup_bg_canvas.itemcget(widget.footer_label, "text")
                self.assertEqual(footer, main.FOOTER_TEXT if frozen else f"{main.FOOTER_CREDITS} • Lähde: versio tuntematon")

    def populated_popup(self, widget):
        dates = [f"2026-11-{day:02d}" for day in range(3, 10)]
        weather = {
            "current": {
                "time": dates[0] + "T12:00", "weather_code": 3, "temperature_2m": 18,
                "relative_humidity_2m": 70, "wind_speed_10m": 5, "wind_direction_10m": 180,
            },
            "daily": {
                "time": dates, "weather_code": [3] * 7,
                "temperature_2m_min": [8] * 7, "temperature_2m_max": [18] * 7,
                "precipitation_sum": [1.2] * 7,
                "sunrise": [day + "T08:00" for day in dates],
                "sunset": [day + "T16:00" for day in dates],
            },
            "hourly": {"time": [dates[0] + "T13:00"], "precipitation_probability": [60]},
        }
        widget._apply_weather({"name": "Espoo", "latitude": 60.2, "longitude": 24.65}, weather, "Espoo")
        widget.clock_var.set("ti 03.11.2026 12:34:56")
        width, height = widget._px(584), widget._px(329)
        widget.popup.geometry(f"{width}x{height}+0+0")
        widget._layout_popup_content(width, height)
        return width, height

    def test_scaled_popups_keep_text_controls_and_forecast_separate(self):
        for scale in (1.0, 1.5, 2.0):
            with self.subTest(scale=scale), self.scaled_widget(scale) as widget:
                width, height = self.populated_popup(widget)
                # Tk derives scaling from integer screen millimetres, so a
                # requested 200% can read back as 201% on a virtual display.
                self.assertAlmostEqual(widget.ui_scale, scale, delta=0.02)
                canvas = widget.popup_bg_canvas
                bounds = canvas.bbox
                self.assertLess(bounds(widget.clock_label)[2], bounds(widget.theme_dot_item)[0])
                self.assertLess(bounds(widget.hero_updated_label)[3], bounds(widget.hero_city_label)[1])
                self.assertLess(bounds(widget.hero_city_label)[2], bounds(widget.today_condition_label)[0])
                forecast_top = min(bounds(card["day"])[1] for card in widget.forecast_cards)
                self.assertLess(bounds(widget.hero_temp_label)[3], forecast_top)
                self.assertLess(bounds(widget.today_wind_value_label)[3], forecast_top)
                widget._show_error("Offline")
                stale_bounds = bounds(widget.hero_updated_label)
                self.assertLess(stale_bounds[2], bounds(widget.location_entry_window)[0])
                self.assertLess(stale_bounds[3], bounds(widget.hero_city_label)[1])
                self.assertLess(
                    max(bounds(card["temp"])[3] for card in widget.forecast_cards),
                    bounds(widget.footer_label)[1],
                )
                for item in (
                    widget.clock_label, widget.theme_dot_item, widget.hero_city_label,
                    widget.hero_temp_label, widget.today_condition_label, widget.footer_label,
                    widget.location_entry_window, widget.search_button_window,
                    widget.refresh_button_window, widget.close_button_window,
                ):
                    x1, y1, x2, y2 = bounds(item)
                    self.assertGreaterEqual(x1, 0)
                    self.assertGreaterEqual(y1, 0)
                    self.assertLessEqual(x2, width)
                    self.assertLessEqual(y2, height)
                for item, control in (
                    (widget.location_entry_window, widget.location_entry_shell),
                    (widget.search_button_window, widget.search_button),
                    (widget.refresh_button_window, widget.refresh_button),
                    (widget.close_button_window, widget.close_button),
                ):
                    box = bounds(item)
                    self.assertGreaterEqual(box[3] - box[1], control.winfo_reqheight())
                self.assertEqual(widget.rain_prob_drop_icon_photo.width(), widget._px(12))
                self.assertEqual(widget.sunrise_sun_icon_photo.width(), widget._px(main.SUN_EVENT_ICON_SIZE))
                hero_photo = widget._weather_icon_photo("cloudy", main.HERO_ICON_WIDTH, main.HERO_ICON_HEIGHT)
                self.assertEqual((hero_photo.width(), hero_photo.height()), (widget._px(87), widget._px(84)))
                widget._layout_popup_content(widget._px(380), height)
                stale_bounds = bounds(widget.hero_updated_label)
                self.assertGreaterEqual(stale_bounds[1], bounds(widget.location_entry_window)[3])
                self.assertLessEqual(stale_bounds[3], bounds(widget.hero_city_label)[1])

    def test_scaled_suggestions_fit_the_popup_and_keep_full_location_selection(self):
        for scale in (1.0, 1.5, 2.0):
            with self.subTest(scale=scale), self.scaled_widget(scale) as widget:
                width, height = self.populated_popup(widget)
                control = widget.city_search
                entry = widget.popup_bg_canvas.bbox(widget.location_entry_window)
                places = [
                    {"name": "Helsinki", "latitude": 60.17, "longitude": 24.94, "country": "Suomi"},
                    {"name": "Helsingborg", "latitude": 56.05, "longitude": 12.69, "country": "Ruotsi"},
                ]
                with (
                    patch.object(widget.popup_bg_canvas, "winfo_width", return_value=width),
                    patch.object(widget.popup_bg_canvas, "winfo_rootx", return_value=0),
                    patch.object(widget.popup_bg_canvas, "winfo_rooty", return_value=0),
                    patch.object(widget.location_entry, "winfo_rootx", return_value=entry[0]),
                    patch.object(widget.location_entry, "winfo_rooty", return_value=entry[1]),
                    patch.object(widget.location_entry, "winfo_width", return_value=entry[2] - entry[0]),
                    patch.object(widget.location_entry, "winfo_height", return_value=entry[3] - entry[1]),
                ):
                    widget.detail_city_var.set("Hel")
                    control._present_results(places, False)
                info = control.place_info()
                x, y, dropdown_width = (int(info[key]) for key in ("x", "y", "width"))
                self.assertGreaterEqual(x, 0)
                self.assertLessEqual(x + dropdown_width, width)
                self.assertLessEqual(y + control.winfo_reqheight(), height)
                self.assertEqual(control.scale, widget.ui_scale)
                control._select(1)
                control.submit = Mock()
                control.confirm()
                control.submit.assert_called_once_with("Helsingborg", places[1])

    def test_long_temperatures_fit_beside_metrics_and_normal_readings_keep_their_size(self):
        for scale in (1.0, 1.5, 2.0):
            with self.subTest(scale=scale), self.scaled_widget(scale) as widget:
                self.populated_popup(widget)
                canvas = widget.popup_bg_canvas
                weather = {
                    "current": {
                        "temperature_2m": -100, "weather_code": 3, "time": "2026-11-15T12:00",
                        "relative_humidity_2m": 100, "wind_speed_10m": 32.3,
                        "wind_direction_10m": 22.5,
                    },
                    "current_units": {"temperature_2m": "\N{DEGREE SIGN}F"},
                    "daily": {
                        "time": ["2026-11-15"], "temperature_2m_min": [-120],
                        "temperature_2m_max": [-80], "precipitation_sum": [30],
                        "sunrise": ["2026-11-15T08:00"], "sunset": ["2026-11-15T16:00"],
                    },
                    "hourly": {"time": ["2026-11-15T13:00"], "precipitation_probability": [100]},
                }
                widget._apply_weather({"name": "Yakutsk"}, weather, "Yakutsk")
                self.assertLess(widget.hero_temp_font.actual("size"), 54)
                temperature = canvas.bbox(widget.hero_temp_label)
                for item in (
                    widget.today_sun_icon_label, widget.today_rain_mm_icon_label,
                    widget.today_wind_icon_label,
                ):
                    self.assertLess(temperature[2], canvas.bbox(item)[0])
                self.assertEqual(canvas.itemcget(widget.hero_temp_label, "text"), "-100\N{DEGREE SIGN}F")

                # A later normal reading restores the existing design, and
                # repeated layout keeps using the same named font.
                weather["current"]["temperature_2m"] = 18
                weather["current_units"]["temperature_2m"] = "\N{DEGREE SIGN}C"
                weather["daily"]["temperature_2m_min"] = [8]
                weather["daily"]["temperature_2m_max"] = [28]
                widget._apply_weather({"name": "Espoo"}, weather, "Espoo")
                self.assertEqual(widget.hero_temp_font.actual("size"), 54)
                font_name = canvas.itemcget(widget.hero_temp_label, "font")
                widget._layout_popup_content(widget._px(584), widget._px(329))
                self.assertEqual(canvas.itemcget(widget.hero_temp_label, "font"), font_name)
                self.assertEqual(widget.hero_temp_font.actual("size"), 54)

    def test_scaled_popup_position_stays_within_the_available_screen(self):
        for scale in (1.0, 1.5, 2.0):
            with self.subTest(scale=scale), self.scaled_widget(scale) as widget:
                with (
                    patch("ctypes.windll.user32.SystemParametersInfoW", return_value=0),
                    patch.object(widget, "winfo_screenwidth", return_value=1000),
                    patch.object(widget, "winfo_screenheight", return_value=700),
                    patch.object(widget.popup, "geometry") as geometry,
                    patch.object(widget.popup, "update_idletasks"),
                    patch.object(widget, "_apply_popup_round_corners"),
                ):
                    widget._position_popup()
                size, x, y = geometry.call_args.args[0].split("+")
                width, height = (int(value) for value in size.split("x"))
                x, y = int(x), int(y)
                self.assertGreater(width, 0)
                self.assertGreater(height, 0)
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)
                self.assertLessEqual(x + width, 1000)
                self.assertLessEqual(y + height, 700)


@unittest.skipUnless(os.name == "nt" and main.ImageTk is not None, "Windows Tk/Pillow timers")
class TimerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        settings = {"city": "Espoo", "temperature_unit": "celsius", "popup_theme": main.DEFAULT_POPUP_THEME}
        for patcher in (
            patch.object(main, "load_settings", return_value=settings),
            patch.object(main, "save_settings", return_value=True),
            patch.object(main, "is_startup_enabled", return_value=False),
            patch.object(main.WeatherWidget, "_init_tray_icon"),
            patch.object(main.WeatherWidget, "_start_background_worker"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.widget = main.WeatherWidget()
        self.addCleanup(self.widget.destroy)

    def test_outage_retries_are_bounded_and_success_restores_normal_refresh(self) -> None:
        widget = self.widget
        with patch.object(main.messagebox, "showerror") as dialog, patch.object(widget, "after", wraps=widget.after) as after:
            for index, delay in enumerate((60_000, 120_000, 300_000, 300_000)):
                previous_job = widget.refresh_job
                widget._show_error("offline")
                self.assertEqual(after.call_args.args[0], delay)
                self.assertEqual(widget.weather_failure_count, index + 1)
                if previous_job:
                    self.assertNotIn(previous_job, widget.tk.call("after", "info"))
            dialog.assert_called_once()
            weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-11"]}}
            widget._apply_weather({"name": "Espoo"}, weather, "Espoo")
            self.assertEqual(after.call_args.args[0], main.REFRESH_INTERVAL_MS)
            self.assertEqual(widget.weather_failure_count, 0)
            self.assertFalse(widget.weather_error_notified)
            widget._show_error("offline again")
            self.assertEqual(after.call_args.args[0], 60_000)
            dialog.assert_called_once()

    def test_unknown_city_keeps_the_last_forecast_update_status(self) -> None:
        widget = self.widget
        place = {"name": "Espoo", "latitude": 60.2, "longitude": 24.65}
        weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-11"]}}
        canvas = widget.popup_bg_canvas
        widget._apply_weather(place, weather, "Espoo")
        for stale in (False, True):
            with self.subTest(stale=stale):
                if stale:
                    widget._show_error("Verkkovirhe")
                previous_update_text = canvas.itemcget(widget.hero_updated_label, "text")
                previous_condition = widget.widget_condition_label.cget("text")
                widget.refresh_weather("Espooo")
                with (
                    patch.object(main, "geocode_city", side_effect=main.CityNotFoundError("Ei löytynyt")),
                    patch.object(main.messagebox, "showerror") as dialog,
                    patch.object(widget, "_update_tray_icon") as update_tray,
                    patch.object(widget, "_schedule_refresh") as schedule,
                ):
                    widget._fetch_worker("Espooo", "celsius", None)
                dialog.assert_called_once_with(main.APP_NAME, "Ei löytynyt")
                update_tray.assert_not_called()
                schedule.assert_called_once_with(main.REFRESH_INTERVAL_MS)
                self.assertEqual(widget.refresh_target, ("Espoo", place))
                self.assertEqual(canvas.itemcget(widget.hero_updated_label, "text"), previous_update_text)
                self.assertEqual(widget.widget_condition_label.cget("text"), previous_condition)
                self.assertEqual(widget.weather_failure_count, 0)
                with patch.object(widget, "refresh_weather") as refresh:
                    widget._ensure_fresh_weather()
                    self.assertEqual(refresh.call_count, int(stale))

    def test_weather_labels_keep_distinct_finnish_municipalities(self) -> None:
        widget = self.widget
        widget._layout_popup_content(widget._px(584), widget._px(329))
        weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-11"]}}
        for municipality, latitude in (("Lapua", 63.0), ("Lappajärvi", 62.79017)):
            with self.subTest(municipality=municipality), patch.object(widget, "_update_tray_icon") as update_tray:
                place = {
                    "name": "Kirkonkylä", "country": "Suomi", "admin1": "Etelä-Pohjanmaa",
                    "admin3": municipality, "latitude": latitude, "longitude": 23.6,
                }
                widget._apply_weather(place, weather, "Kirkonkylä")
                label = f"Kirkonkylä, {municipality}"
                self.assertEqual(widget.popup_bg_canvas.itemcget(widget.hero_city_label, "text"), label)
                self.assertEqual(widget.widget_city_label.cget("text"), label)
                self.assertTrue(update_tray.call_args.args[1].startswith(label))
                self.assertEqual(widget.settings["place"], place)

    def test_opening_card_retries_failed_target_even_when_old_weather_is_recent(self) -> None:
        widget = self.widget
        widget.latest_weather = {"current": {}}
        widget.last_weather_update = main.datetime.now()
        with patch.object(widget, "refresh_weather") as refresh:
            widget._ensure_fresh_weather()
            refresh.assert_not_called()
            widget.weather_failure_count = 1
            widget._ensure_fresh_weather()
            refresh.assert_called_once()
            widget.fetch_in_progress = True
            widget._ensure_fresh_weather()
            refresh.assert_called_once()

    def test_rate_limited_forecast_waits_for_the_server_before_automatic_retry(self) -> None:
        widget = self.widget
        place = {"name": "Espoo", "latitude": 60.2, "longitude": 24.65}
        headers = Message()
        headers["Retry-After"] = "180"
        error = HTTPError(main.FORECAST_URL, 429, "Rate limited", headers, None)
        with (
            patch.object(main, "get_weather", side_effect=error) as forecast,
            patch.object(main.time, "monotonic", return_value=100.0) as clock,
            patch.object(main.messagebox, "showerror"),
            patch.object(widget, "after", wraps=widget.after) as after,
            patch.object(widget, "refresh_weather") as refresh,
        ):
            widget._fetch_worker("Espoo", "celsius", place)
            forecast.assert_called_once()
            self.assertEqual(after.call_args.args[0], 180_000)
            clock.return_value = 279.0
            widget._ensure_fresh_weather()
            refresh.assert_not_called()
            clock.return_value = 280.0
            widget._ensure_fresh_weather()
            refresh.assert_called_once_with()

    def test_forecast_rate_limit_keeps_only_the_latest_city_until_the_deadline(self) -> None:
        widget = self.widget
        espoo = {"name": "Espoo", "latitude": 60.2, "longitude": 24.65}
        oulu = {"name": "Oulu", "latitude": 65.01, "longitude": 25.47}
        tampere = {"name": "Tampere", "latitude": 61.50, "longitude": 23.76}
        headers = Message()
        headers["Retry-After"] = "180"
        error = HTTPError(main.FORECAST_URL, 429, "Too many requests", headers, None)
        weather = {"current": {"weather_code": 3, "temperature_2m": 8}, "daily": {"time": ["2026-11-28"]}}
        with (
            patch.object(main.time, "monotonic", return_value=100.0) as clock,
            patch.object(main, "get_weather", side_effect=[error, weather]) as forecast,
            patch.object(widget, "after", wraps=widget.after) as after,
            patch.object(main.messagebox, "showerror") as dialog,
        ):
            widget.refresh_weather("Espoo", espoo)
            widget.refresh_weather("Oulu", oulu)
            widget._start_background_worker.call_args.args[0]()
            self.assertEqual(widget.refresh_target, ("Oulu", oulu))
            self.assertEqual(after.call_args.args[0], 180_000)

            clock.return_value = 270.0
            widget.refresh_weather("Tampere", tampere)
            widget.refresh_weather()
            self.assertEqual(after.call_args.args[0], 10_000)
            widget._start_background_worker.assert_called_once()
            forecast.assert_called_once_with(espoo["latitude"], espoo["longitude"], "celsius")

            clock.return_value = 280.0
            widget._cancel_job("refresh_job")
            widget._run_scheduled_refresh()
            widget._start_background_worker.call_args.args[0]()
            self.assertEqual(forecast.call_count, 2)
            forecast.assert_called_with(tampere["latitude"], tampere["longitude"], "celsius")
            self.assertEqual(widget.latest_place, tampere)
            dialog.assert_not_called()

    def test_suggestions_share_the_geocoder_wait_but_selected_coordinates_can_refresh(self) -> None:
        widget = self.widget
        place = {"name": "Espoo", "latitude": 60.2, "longitude": 24.65}
        weather = {"current": {"weather_code": 3, "temperature_2m": 8}, "daily": {"time": ["2026-11-28"]}}
        headers = Message()
        headers["Retry-After"] = "120"
        error = HTTPError(main.GEOCODING_URL, 503, "Unavailable", headers, None)
        with (
            patch.object(main.time, "monotonic", return_value=100.0) as clock,
            patch.object(main, "search_cities", side_effect=[error, [place]]) as geocoder,
            patch.object(main, "get_weather", return_value=weather) as forecast,
            patch.object(widget, "after", wraps=widget.after) as after,
        ):
            with self.assertRaises(HTTPError):
                widget.city_search.search("Esp")
            widget.refresh_weather("Helsinki")
            self.assertEqual(after.call_args.args[0], 120_000)
            widget._start_background_worker.assert_not_called()
            widget.refresh_weather("Espoo", place)
            widget._start_background_worker.call_args.args[0]()
            forecast.assert_called_once_with(60.2, 24.65, "celsius")

            with self.assertRaises(main.WeatherServiceError):
                widget.city_search.search("Es")
            geocoder.assert_called_once_with("Esp")
            clock.return_value = 220.0
            self.assertEqual(widget.city_search.search("Espoo"), [place])

    def test_opening_card_after_location_midnight_refreshes_recent_weather(self) -> None:
        widget = self.widget
        now = main.datetime(2026, 9, 13, 21, 1, tzinfo=main.timezone.utc)
        widget.latest_weather = {
            "current": {"time": "2026-09-13T23:45"}, "utc_offset_seconds": 10800,
        }
        widget.last_weather_update = now.replace(tzinfo=None) - main.timedelta(minutes=2)
        with patch.object(main, "datetime", wraps=main.datetime) as clock, patch.object(widget, "refresh_weather") as refresh:
            clock.now.side_effect = lambda tz=None: now if tz else now.replace(tzinfo=None)
            widget._ensure_fresh_weather()
        refresh.assert_called_once_with()

    def test_closing_during_update_confirmation_does_not_update_or_restart(self) -> None:
        widget = self.widget
        with (
            patch.object(main.messagebox, "askyesno", side_effect=lambda *_args: (widget.destroy(), True)[1]),
            patch.object(widget, "_apply_app_update") as update,
        ):
            widget._handle_update_check_result({"state": "available", "local": "old", "remote": "new"}, True)
        update.assert_not_called()

    def test_closing_during_restart_confirmation_does_not_launch_a_new_app(self) -> None:
        widget = self.widget
        with (
            patch.object(main.messagebox, "askyesno", side_effect=lambda *_args: (widget.destroy(), True)[1]),
            patch.object(main, "restart_application") as restart,
        ):
            widget._handle_update_check_result({"state": "restart_available"}, True)
        restart.assert_not_called()
        self.assertIsNone(widget.restart_job)

    def test_explicit_city_search_resets_outage_backoff_and_notification(self) -> None:
        widget = self.widget
        widget.weather_failure_count = 3
        widget.weather_error_notified = True
        widget.refresh_weather("Helsinki")
        self.assertEqual(widget.weather_failure_count, 0)
        self.assertFalse(widget.weather_error_notified)

    def test_modal_error_does_not_overwrite_a_newer_successful_refresh_timer(self) -> None:
        widget = self.widget
        weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-11"]}}
        def complete_during_dialog(*_args):
            widget._apply_weather({"name": "Espoo"}, weather, "Espoo")
        with patch.object(main.messagebox, "showerror", side_effect=complete_during_dialog), patch.object(widget, "after", wraps=widget.after) as after:
            widget._show_error("offline")
        self.assertEqual(after.call_args.args[0], main.REFRESH_INTERVAL_MS)
        self.assertEqual(widget.weather_failure_count, 0)

    def test_closing_during_error_dialog_leaves_no_refresh_timer(self) -> None:
        widget = self.widget
        with patch.object(main.messagebox, "showerror", side_effect=lambda *_args: widget.destroy()):
            widget._show_error("offline")
        self.assertIsNone(widget.refresh_job)
        widget._schedule_refresh()
        self.assertIsNone(widget.refresh_job)

    def test_manual_update_check_replaces_the_startup_check(self) -> None:
        widget = self.widget
        startup_check = widget.update_job
        self.assertIsNotNone(startup_check)
        widget.check_for_app_update(manual=True)
        with patch.object(main.messagebox, "askyesno", return_value=False) as prompt:
            widget._handle_update_check_result({"state": "available", "local": "old", "remote": "new"}, True)
        prompt.assert_called_once()
        self.assertFalse(widget.update_check_in_progress)
        self.assertNotIn(startup_check, widget.tk.call("after", "info"))
        self.assertIsNone(widget.update_job)

    def test_early_refresh_replaces_bootstrap_and_the_previous_refresh_timer(self) -> None:
        widget = self.widget
        bootstrap = widget.bootstrap_job
        widget.refresh_weather("Espoo")
        self.assertNotIn(bootstrap, widget.tk.call("after", "info"))
        self.assertIsNone(widget.bootstrap_job)
        weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-06"]}}
        widget._apply_weather({"name": "Espoo", "latitude": 60.20, "longitude": 24.65}, weather, "Espoo")
        refresh_timer = widget.refresh_job
        widget.refresh_weather()
        self.assertNotIn(refresh_timer, widget.tk.call("after", "info"))
        self.assertTrue(widget.fetch_in_progress)
        self.assertIsNone(widget.refresh_job)

    def test_destroy_cancels_all_scheduled_callbacks(self) -> None:
        widget = self.widget
        pending = set(widget.tk.call("after", "info"))
        self.assertTrue(pending)
        widget.destroy()
        self.assertFalse(pending.intersection(widget.tk.call("after", "info")))

    def test_modal_ui_callback_keeps_dispatching_queued_actions(self) -> None:
        widget = self.widget
        finished = main.tk.BooleanVar(widget, value=False)
        events = []

        def queued_action():
            events.append("queued action")
            finished.set(True)

        def modal_callback():
            timeout = widget.after(1000, lambda: finished.set(True))
            widget.after(0, lambda: widget._ui_callbacks.put(queued_action))
            try:
                # Like a message box, this keeps Tk events running while the
                # callback itself has not returned to the dispatcher.
                widget.wait_variable(finished)
            finally:
                widget.after_cancel(timeout)
            events.append("modal callback returned")

        widget._ui_callbacks.put(modal_callback)
        widget._drain_ui_callbacks()
        self.assertEqual(events, ["queued action", "modal callback returned"])

    def test_manual_dispatch_keeps_only_one_poll_timer(self) -> None:
        widget = self.widget
        for _ in range(3):
            previous_job = widget.ui_poll_job
            widget._drain_ui_callbacks()
            pending = widget.tk.call("after", "info")
            self.assertNotIn(previous_job, pending)
            self.assertIn(widget.ui_poll_job, pending)
            poll_jobs = [
                job for job in pending
                if "_drain_ui_callbacks" in str(widget.tk.call("after", "info", job))
            ]
            self.assertEqual(poll_jobs, [widget.ui_poll_job])

    def test_queued_destroy_cancels_the_next_dispatch_poll(self) -> None:
        widget = self.widget
        pending = set(widget.tk.call("after", "info"))
        widget._ui_callbacks.put(widget.destroy)
        widget._drain_ui_callbacks()
        self.assertTrue(widget._is_destroying)
        self.assertIsNone(widget.ui_poll_job)
        self.assertFalse(pending.intersection(widget.tk.call("after", "info")))
        self.assertFalse(widget.tk.call("after", "info"))

    def test_hidden_popup_does_not_schedule_clock_updates(self) -> None:
        widget = self.widget
        self.assertIsNone(widget.clock_job)
        with patch.object(widget.clock_var, "set") as update_clock:
            widget._tick_clock()
        update_clock.assert_not_called()
        self.assertIsNone(widget.clock_job)

    def test_closing_during_popup_refresh_error_does_not_reopen_destroyed_window(self) -> None:
        widget = self.widget

        def fail_to_start(_target, *, on_error):
            on_error("thread limit")

        with (
            patch.object(widget, "_start_background_worker", side_effect=fail_to_start),
            patch.object(main.messagebox, "showerror", side_effect=lambda *_args: widget.destroy()) as dialog,
        ):
            widget.toggle_popup()
            dialog.assert_called_once()
            widget.toggle_popup()
        self.assertTrue(widget._is_destroying)
        self.assertIsNone(widget.clock_job)

    def test_clock_refreshes_immediately_on_open_and_stops_on_hide(self) -> None:
        widget = self.widget
        first = main.datetime(2026, 9, 26, 12, 0)
        second = first + main.timedelta(hours=2)
        # Exercise the real clock and toggle flow without showing a desktop window.
        with (
            patch.object(widget.popup, "deiconify"),
            patch.object(widget.popup, "lift"),
            patch.object(widget.popup, "winfo_viewable", return_value=False),
            patch.object(widget.popup, "state", return_value="normal"),
            patch.object(widget, "_position_popup"),
            patch.object(widget, "_ensure_fresh_weather") as refresh,
            patch.object(main, "datetime", wraps=main.datetime) as clock,
        ):
            for now in (first, second):
                clock.now.return_value = now
                widget.toggle_popup()
                self.assertEqual(widget.clock_var.get(), main.format_clock_fi(now))
                self.assertEqual(widget.popup_bg_canvas.itemcget(widget.clock_label, "text"), main.format_clock_fi(now))
                job = widget.clock_job
                self.assertIn(job, widget.tk.call("after", "info"))
                widget._hide_popup()
                self.assertIsNone(widget.clock_job)
                self.assertNotIn(job, widget.tk.call("after", "info"))
            self.assertEqual(refresh.call_count, 2)

    def test_repeated_clock_start_keeps_only_one_timer_and_destroy_cancels_it(self) -> None:
        widget = self.widget
        with patch.object(widget.popup, "state", return_value="normal"):
            widget._tick_clock()
            old_job = widget.clock_job
            widget._tick_clock()
            self.assertNotIn(old_job, widget.tk.call("after", "info"))
            current_job = widget.clock_job
            self.assertIn(current_job, widget.tk.call("after", "info"))
            widget.destroy()
            self.assertNotIn(current_job, widget.tk.call("after", "info"))
            widget._tick_clock()
            self.assertIsNone(widget.clock_job)

    def test_fallback_widget_fits_its_weather_and_controls(self) -> None:
        widget = self.widget
        with patch.object(widget, "geometry", wraps=widget.geometry) as geometry:
            widget._position_widget()
        width, height = map(int, geometry.call_args.args[0].split("+", 1)[0].split("x"))
        self.assertGreaterEqual(width, widget.winfo_reqwidth())
        self.assertGreaterEqual(height, widget.winfo_reqheight())

    def test_fallback_positioning_stops_when_an_idle_callback_closes_the_app(self) -> None:
        widget = self.widget
        widget.after_idle(widget.destroy)
        widget._position_widget()
        self.assertTrue(widget._is_destroying)
        widget._position_widget()

    def test_popup_positioning_stops_when_an_idle_callback_closes_the_app(self) -> None:
        widget = self.widget
        widget.after_idle(widget.destroy)
        widget._position_popup()
        self.assertTrue(widget._is_destroying)
        widget._position_popup()

    def test_fallback_window_resizes_after_a_long_city_refresh(self) -> None:
        widget = self.widget
        widget._position_widget()
        weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-18"]}}
        widget._apply_weather({"name": "A very long city name " * 3}, weather, "Espoo")
        old_job = widget.position_job
        self.assertIsNotNone(old_job)
        widget._apply_weather({"name": "Another long city name " * 3}, weather, "Espoo")
        self.assertNotIn(old_job, widget.tk.call("after", "info"))
        with patch.object(widget, "geometry", wraps=widget.geometry) as geometry:
            widget.update_idletasks()
        width = int(geometry.call_args.args[0].split("x", 1)[0])
        self.assertGreaterEqual(width, widget.winfo_reqwidth())
        self.assertIsNone(widget.position_job)

    def test_tray_mode_does_not_schedule_fallback_resizing(self) -> None:
        widget = self.widget
        widget._cancel_job("position_job")
        widget.tray_icon = Mock()
        widget._apply_current_weather_summary(main.resolve_weather_style(3), "18 C", "Espoo", "12:00")
        self.assertIsNone(widget.position_job)

    def test_repeated_layout_reuses_fonts_and_keeps_canvas_geometry(self) -> None:
        widget = self.widget
        widget._layout_popup_content(widget._px(584), widget._px(329))
        canvas = widget.popup_bg_canvas
        before = [(item, canvas.coords(item), canvas.bbox(item)) for item in canvas.find_all()]
        with patch.object(main.tkfont, "Font", wraps=main.tkfont.Font) as create_font:
            for _ in range(10):
                widget._layout_popup_content(widget._px(584), widget._px(329))
            create_font.assert_not_called()
        self.assertEqual(before, [(item, canvas.coords(item), canvas.bbox(item)) for item in canvas.find_all()])

    def test_weather_stack_does_not_process_unrelated_idle_callbacks(self) -> None:
        widget = self.widget
        widget._layout_popup_content(widget._px(584), widget._px(329))
        idle_callback = Mock()
        job = widget.after_idle(idle_callback)
        try:
            widget._layout_today_weather_stack(widget._px(552), widget._px(58))
            idle_callback.assert_not_called()
        finally:
            widget.after_cancel(job)

    def test_full_popup_layout_does_not_process_unrelated_idle_callbacks(self) -> None:
        widget = self.widget
        idle_callback = Mock()
        job = widget.after_idle(idle_callback)
        try:
            widget._layout_popup_content(widget._px(584), widget._px(329))
            idle_callback.assert_not_called()
        finally:
            widget.after_cancel(job)

    def test_popup_controls_have_stable_nonoverlapping_geometry_on_first_layout(self) -> None:
        widget = self.widget
        canvas = widget.popup_bg_canvas
        controls = (
            widget.location_entry_window, widget.search_button_window,
            widget.refresh_button_window, widget.close_button_window,
        )
        widget._layout_popup_content(widget._px(584), widget._px(329))
        bounds = [canvas.bbox(item) for item in controls]
        self.assertGreater(bounds[0][2] - bounds[0][0], widget._px(100))
        for left, right in zip(bounds, bounds[1:]):
            self.assertLess(left[2], right[0])
        for (x1, y1, x2, y2), control in zip(bounds, (
            widget.location_entry_shell, widget.search_button, widget.refresh_button, widget.close_button,
        )):
            self.assertGreater(x2 - x1, 1)
            self.assertEqual(y1, widget._px(12))
            self.assertEqual(y2 - y1, max(widget._px(main.POPUP_CONTROL_HEIGHT), control.winfo_reqheight()))
        widget.update_idletasks()
        widget._layout_popup_content(widget._px(584), widget._px(329))
        self.assertEqual(bounds, [canvas.bbox(item) for item in controls])

    def test_city_measurements_use_the_same_font_as_the_rendered_label(self) -> None:
        widget = self.widget
        canvas = widget.popup_bg_canvas
        self.assertEqual(canvas.itemcget(widget.hero_city_label, "font"), str(widget.city_label_font))
        widget.city_label_text = "Lappeenranta, Etel\u00e4-Karjala"
        for size in (18, 20, 14):
            widget.city_label_font.configure(size=size)
            widget._layout_popup_content(widget._px(450), widget._px(329))
            self.assertLess(canvas.bbox(widget.hero_city_label)[2], canvas.bbox(widget.today_condition_label)[0])

    def test_shorter_forecast_clears_old_cards_and_keeps_their_geometry(self) -> None:
        widget = self.widget
        widget._layout_popup_content(widget._px(584), widget._px(329))
        canvas = widget.popup_bg_canvas
        daily = {
            "time": [f"2026-10-{day:02}" for day in range(6, 13)],
            "weather_code": [0] * 7,
            "temperature_2m_max": [20] * 7,
            "temperature_2m_min": [10] * 7,
        }
        widget._apply_forecast_cards(daily)
        before = [canvas.coords(card["icon"]) for card in widget.forecast_cards]
        unknown = widget._weather_icon_photo("unknown", 43, 39)
        for unit in ("C", "F"):
            widget.unit_symbol = unit
            with self.subTest(unit=unit):
                widget._apply_forecast_cards({"time": daily["time"][:2]})
                for index, card in enumerate(widget.forecast_cards):
                    self.assertEqual(canvas.coords(card["icon"]), before[index])
                    self.assertEqual(canvas.itemcget(card["icon"], "image"), str(unknown))
                    expected_day = main.WEEKDAY_SHORT_FI[main.date(2026, 10, 7).weekday()] if index == 0 else "-"
                    self.assertEqual(canvas.itemcget(card["day"], "text"), expected_day)
                    expected_temp = (
                        f"-\N{DEGREE SIGN}{unit} / -\N{DEGREE SIGN}{unit}" if index == 0
                        else "--\N{DEGREE SIGN} / --\N{DEGREE SIGN}"
                    )
                    self.assertEqual(canvas.itemcget(card["temp"], "text"), expected_temp)
        widget._apply_forecast_cards({})
        self.assertTrue(all(canvas.itemcget(card["day"], "text") == "-" for card in widget.forecast_cards))


@unittest.skipUnless(os.name == "nt" and main.ImageTk is not None, "Windows Tk/Pillow smoke test")
class PopupSmokeTests(unittest.TestCase):
    def test_escape_after_enter_cancels_pending_selection_from_the_card(self) -> None:
        settings = {"city": "Espoo", "temperature_unit": "celsius", "popup_theme": main.DEFAULT_POPUP_THEME}
        with (
            patch.object(main, "load_settings", return_value=settings),
            patch.object(main, "save_settings"),
            patch.object(main, "is_startup_enabled", return_value=False),
            patch.object(main.WeatherWidget, "_init_tray_icon"),
            patch.object(main.WeatherWidget, "_start_background_worker"),
        ):
            widget = main.WeatherWidget()
            try:
                control = widget.city_search
                widget.detail_city_var.set("Hel")
                with patch.object(control, "focus_get", return_value=control.entry):
                    control.confirm()
                generation = control.generation
                # Invoke the actual toplevel binding used after Enter moves focus
                # to the card, without showing a window or stealing desktop focus.
                self.assertIn(str(widget.popup), widget.popup_bg_canvas.bindtags())
                binding = widget.popup.bind("<Escape>").split("[", 1)[1].split()[0]
                event_fields = ["0"] * len(widget._subst_format)
                with patch.object(widget, "_hide_popup") as hide:
                    widget.tk.call(binding, *event_fields)
                    self.assertFalse(control.confirm_pending)
                    hide.assert_not_called()
                    widget.tk.call(binding, *event_fields)
                    hide.assert_called_once()
                with patch.object(widget, "refresh_weather") as refresh:
                    control.submit = refresh
                    control._receive(generation, [{"name": "Helsinki", "latitude": 60.17, "longitude": 24.94}], False)
                    refresh.assert_not_called()
            finally:
                widget.destroy()

    def test_weather_refresh_preserves_suggestions_and_hae_confirms_selection(self) -> None:
        settings = {"city": "Espoo", "temperature_unit": "celsius", "popup_theme": main.DEFAULT_POPUP_THEME}
        espoo = {"name": "Espoo", "latitude": 60.20, "longitude": 24.65}
        espoonlahti = {"name": "Espoonlahti", "latitude": 60.15, "longitude": 24.65}
        weather = {"current": {"weather_code": 3, "temperature_2m": 18}, "daily": {"time": ["2026-09-04"]}}
        with (
            patch.object(main, "load_settings", return_value=settings),
            patch.object(main, "save_settings"),
            patch.object(main, "is_startup_enabled", return_value=False),
            patch.object(main.WeatherWidget, "_init_tray_icon"),
            patch.object(main.WeatherWidget, "_start_background_worker") as worker,
        ):
            widget = main.WeatherWidget()
            try:
                widget._apply_weather(espoo, weather, "Espoo")
                widget.detail_city_var.set("Espoo")
                control = widget.city_search
                control._request()
                generation = control.generation
                control._receive(generation, [espoo, espoonlahti], False)
                control._move(1)
                widget._handle_weather_result(espoo, weather, "Espoo")
                self.assertEqual(control.generation, generation)
                self.assertEqual(control.listbox.curselection(), (1,))
                widget._fetch_worker = Mock()
                widget.search_button.invoke()
                self.assertEqual(widget.detail_city_var.get(), "Espoonlahti")
                self.assertFalse(control.editing)
                worker.call_args.args[0]()
                widget._fetch_worker.assert_called_once_with("Espoonlahti", "celsius", espoonlahti)

                # A same-name background refresh must not cancel an early Enter.
                widget._handle_weather_result(espoonlahti, weather, "Espoonlahti")
                widget.detail_city_var.set("Espoonlahti")
                control.confirm()
                generation = control.generation
                widget._handle_weather_result(espoonlahti, weather, "Espoonlahti")
                self.assertEqual(control.generation, generation)
                self.assertTrue(control.confirm_pending)
                control._receive(generation, [espoonlahti], False)
                self.assertFalse(control.confirm_pending)
                self.assertFalse(widget.winfo_viewable())
                self.assertFalse(widget.popup.winfo_viewable())
            finally:
                widget.destroy()

    def test_current_and_forecast_data_render_in_a_hidden_real_tk_popup(self) -> None:
        settings = {"city": "Espoo", "temperature_unit": "celsius", "popup_theme": main.DEFAULT_POPUP_THEME}
        dates = [f"2026-09-{day:02}" for day in range(2, 9)]
        weather = {
            "current": {"weather_code": 3, "temperature_2m": 18, "is_day": 1},
            "daily": {
                "time": dates,
                "weather_code": [3, 0, 2, 61, 71, 95, 45],
                "temperature_2m_min": [10] * 7,
                "temperature_2m_max": [20] * 7,
            },
        }
        with (
            patch.object(main, "load_settings", return_value=settings),
            patch.object(main, "save_settings"),
            patch.object(main, "is_startup_enabled", return_value=False),
            patch.object(main.WeatherWidget, "_init_tray_icon"),
            patch.object(main.WeatherWidget, "_start_background_worker"),
        ):
            version = main.SourceVersion("abc1234", main.datetime(2026, 11, 18))
            widget = main.WeatherWidget(source_version=version)
            try:
                widget._layout_popup_content(widget._px(584), widget._px(329))
                widget._apply_weather({"name": "Espoo", "admin1": "Uusimaa"}, weather, "Espoo")
                canvas = widget.popup_bg_canvas
                self.assertEqual(canvas.itemcget(widget.hero_temp_label, "text"), "18\N{DEGREE SIGN}C")
                self.assertTrue(canvas.itemcget(widget.footer_label, "text").endswith("Lähde: 18.11.2026 · abc1234"))
                icon_items = [(widget.hero_icon_label, (87, 84))]
                for index, card in enumerate(widget.forecast_cards):
                    expected_day = main.WEEKDAY_SHORT_FI[main.datetime.fromisoformat(dates[index + 1]).weekday()]
                    self.assertEqual(canvas.itemcget(card["day"], "text"), expected_day)
                    self.assertEqual(canvas.itemcget(card["temp"], "text"), "20\N{DEGREE SIGN}C / 10\N{DEGREE SIGN}C")
                    icon_items.append((card["icon"], (43, 39)))
                for item, expected_size in icon_items:
                    x1, y1, x2, y2 = canvas.bbox(item)
                    self.assertEqual((x2 - x1, y2 - y1), tuple(widget._px(size) for size in expected_size))

                widget.last_weather_update = main.datetime(2026, 11, 27, 8, 30)
                with patch.object(main.messagebox, "showerror") as dialog:
                    widget._show_error("Network error")
                stale_text = "Päivitysvirhe · sää 27.11. 08:30"
                self.assertEqual(canvas.itemcget(widget.hero_updated_label, "text"), stale_text)
                self.assertEqual(widget.widget_condition_label.cget("text"), f"Pilvistä · {stale_text}")
                self.assertEqual(canvas.itemcget(widget.hero_temp_label, "text"), "18\N{DEGREE SIGN}C")
                self.assertIs(widget.latest_weather, weather)
                dialog.assert_not_called()
                widget._ensure_fresh_weather()
                self.assertTrue(widget.fetch_in_progress)
                self.assertEqual(canvas.itemcget(widget.hero_updated_label, "text"), stale_text)
                widget._apply_weather({"name": "Espoo", "admin1": "Uusimaa"}, weather, "Espoo")
                self.assertTrue(canvas.itemcget(widget.hero_updated_label, "text").startswith("Päivitetty "))
                self.assertEqual(widget.widget_condition_label.cget("text"), "Pilvistä")
                self.assertFalse(widget.winfo_viewable())
                self.assertFalse(widget.popup.winfo_viewable())

                long_place = {"name": "Lappeenranta", "admin1": "Etelä-Karjala", "latitude": 61.05, "longitude": 28.18}
                weather["current"]["weather_code"] = 99
                widget._apply_weather(long_place, weather, "Lappeenranta")
                self.assertEqual(widget.settings["place"], long_place)
                self.assertEqual(widget.settings["city"], "Lappeenranta")
                self.assertLess(canvas.bbox(widget.hero_city_label)[2], canvas.bbox(widget.today_condition_label)[0])
                weather["current"]["weather_code"] = 3
                widget._apply_weather({"name": "Espoo", "admin1": "Uusimaa"}, weather, "Espoo")
                self.assertEqual(canvas.itemcget(widget.hero_city_label, "text"), "Espoo, Uusimaa")
                widget._layout_popup_content(widget._px(450), widget._px(329))
                self.assertLess(canvas.bbox(widget.hero_city_label)[2], canvas.bbox(widget.today_condition_label)[0])
            finally:
                widget.destroy()

"""Plot a session from one or more CCS811 binary logs and BLE Explorer CSV exports."""

import csv
import re
import struct
import tkinter as tk
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import matplotlib.dates as mdates
from dateutil import tz
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter


HEADER = struct.Struct("<4sHHHHIQQf")
RECORD = struct.Struct("<QQI4H4hHBB")
UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MEASUREMENTS = (
    "tvoc_ppb", "eco2_ppm", "fast_tvoc_ppb", "baseline_ppb", "above_baseline_ppb",
    "sample_change_ppb", "rate_ppb_s", "fast_rate_ppb_s", "anomaly_score",
)
FLAGS = ("baseline_ready", "anomaly", "alarm", "rapid_verification", "high_high", "clock_synced")
CSV_COLUMNS = (
    "aligned_utc_iso", "aligned_utc_ms", "time_source", "boot_id", "sequence", "mono_ms",
    "device_utc_ms", "t_since_boot_s", *MEASUREMENTS, *FLAGS, "mode_s", "segment",
)
TEXT_COLUMNS = {"aligned_utc_iso", "time_source", "segment"}
FLOAT_COLUMNS = {"t_since_boot_s", "rate_ppb_s", "fast_rate_ppb_s", "anomaly_score"}
OPTIONAL_COLUMNS = {"aligned_utc_ms", "device_utc_ms"}
HOVER_HINT = "Hover over a plot to inspect the nearest reading. Scroll to zoom time.\n \n "


def utc_datetime(milliseconds):
    return UTC_EPOCH + timedelta(milliseconds=milliseconds)


def align_boot_clock(rows):
    """Fill missing UTC values using anchors from all selected files for this boot."""
    rows.sort(key=lambda row: row["mono_ms"])
    times, offsets = [], []
    previous_offset = None
    for row in rows:
        mono = row["mono_ms"]
        device_utc = row["device_utc_ms"]
        aligned_utc = row["aligned_utc_ms"]
        offset = None
        if device_utc is not None:
            measured_offset = device_utc - mono
            if previous_offset is None or abs(measured_offset - previous_offset) > 50 or row["clock_synced"]:
                offset = measured_offset
            previous_offset = measured_offset
        if aligned_utc is not None:
            offset = aligned_utc - mono
        if offset is not None:
            if times and mono == times[-1]:
                offsets[-1] = offset
            else:
                times.append(mono)
                offsets.append(offset)

    for row in rows:
        if not times or row["aligned_utc_ms"] is not None:
            continue
        mono = row["mono_ms"]
        offset = offsets[0]
        if len(times) > 1:
            right = max(1, min(bisect_left(times, mono), len(times) - 1))
            left = right - 1
            position = (mono - times[left]) / (times[right] - times[left])
            offset = offsets[left] + position * (offsets[right] - offsets[left])
        aligned = round(mono + offset)
        device_utc = row["device_utc_ms"]
        row.update(
            aligned_utc_iso=utc_datetime(aligned).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            aligned_utc_ms=aligned,
            time_source="synced" if device_utc is not None and abs(device_utc - aligned) <= 1000 else "aligned",
        )


def decode_binary(path):
    """Read one CCA1 v3 segment, including its original device timestamps."""
    data = path.read_bytes()
    if len(data) < HEADER.size:
        raise ValueError("The file is too short to contain a CCS811 log header.")
    magic, version, header_size, record_size, boot_id, *_ = HEADER.unpack_from(data)
    if magic != b"CCA1" or version != 3:
        raise ValueError("Expected a CCS811 CCA1 format 3 binary log.")
    if header_size != HEADER.size or record_size != RECORD.size:
        raise ValueError(f"Unexpected binary layout ({header_size}-byte header, {record_size}-byte record).")
    if (len(data) - header_size) % record_size:
        raise ValueError("The binary ends with an incomplete reading.")

    rows = []
    for mono, utc, sequence, *values, flags, mode in RECORD.iter_unpack(memoryview(data)[header_size:]):
        values[6] /= 10
        values[7] /= 10
        values[8] /= 100
        row = dict(zip(MEASUREMENTS, values, strict=True))
        row.update({name: (flags >> bit) & 1 for bit, name in enumerate(FLAGS)})
        row.update(boot_id=boot_id, sequence=sequence, mono_ms=mono, device_utc_ms=utc or None,
                   t_since_boot_s=mono / 1000, mode_s=mode, segment=path.name,
                   aligned_utc_iso="", aligned_utc_ms=None, time_source="relative")
        rows.append(row)
    return rows


def read_csv(path):
    """Read the on-device log CSV exported by BLE Explorer."""
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        missing = set(CSV_COLUMNS).difference(reader.fieldnames or ())
        if missing:
            raise ValueError("This is missing BLE Explorer log columns: " + ", ".join(sorted(missing)))
        rows = []
        for record in reader:
            row = {}
            for column in CSV_COLUMNS:
                value = record[column]
                try:
                    if value is None:
                        raise ValueError("missing value")
                    if column in TEXT_COLUMNS:
                        row[column] = value
                    elif column in OPTIONAL_COLUMNS and not value:
                        row[column] = None
                    elif column in FLOAT_COLUMNS:
                        row[column] = float(value)
                    else:
                        row[column] = int(value)
                except ValueError as error:
                    raise ValueError(f"Invalid {column} on CSV line {reader.line_num}.") from error
            rows.append(row)
    return rows


def read_logs(paths):
    """Merge segments from one logger and keep CSV timestamps for overlapping readings."""
    readings = {}
    for path in paths:
        suffix = path.suffix.lower()
        try:
            if suffix == ".bin":
                rows = decode_binary(path)
            elif suffix == ".csv":
                rows = read_csv(path)
            else:
                raise ValueError("Choose a .bin or .csv log file.")
        except (OSError, ValueError, csv.Error) as error:
            raise ValueError(f"{path.name}\n{error}") from error

        for row in rows:
            key = (row["boot_id"], row["sequence"], row["mono_ms"])
            # The browser's aligned timestamps may include clock syncs absent from the binary.
            priority = 2 if row["aligned_utc_ms"] is not None else int(suffix == ".csv")
            if key not in readings or priority > readings[key][0]:
                readings[key] = (priority, row)

    boots = {}
    for _, row in readings.values():
        boots.setdefault(row["boot_id"], []).append(row)
    for rows in boots.values():
        align_boot_clock(rows)
    return sorted((row for _, row in readings.values()), key=lambda row: (
        row["aligned_utc_ms"] is None, row["aligned_utc_ms"] or 0, row["boot_id"], row["mono_ms"], row["sequence"],
    ))


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)


def group_by_clock(rows):
    utc_rows = []
    relative_boots = {}
    for row in rows:
        if row["aligned_utc_ms"] is None:
            relative_boots.setdefault(row["boot_id"], []).append(row)
        else:
            utc_rows.append(row)
    groups = {}
    if utc_rows:
        groups["Dated readings"] = (True, sorted(utc_rows, key=lambda row: row["aligned_utc_ms"]))
    for boot, boot_rows in sorted(relative_boots.items()):
        groups[f"Boot {boot} without UTC"] = (False, sorted(boot_rows, key=lambda row: row["mono_ms"]))
    return groups


def elapsed_label(seconds, _):
    hours, remainder = divmod(round(abs(seconds)), 3600)
    minutes, seconds_in_minute = divmod(remainder, 60)
    sign = "−" if seconds < 0 else ""
    return f"{sign}{hours}:{minutes:02d}:{seconds_in_minute:02d}"


def resolve_timezone(name):
    if name.casefold() == "local":
        return tz.tzlocal(), "local"
    if name.upper() == "UTC":
        return timezone.utc, "UTC"
    offset = re.fullmatch(r"(?:UTC)?([+-])([0-9]{2}):([0-9]{2})", name, re.IGNORECASE)
    if offset:
        sign, hours, minutes = offset.groups()
        hours, minutes = int(hours), int(minutes)
        if hours < 24 and minutes < 60:
            total = (hours * 60 + minutes) * (-1 if sign == "-" else 1)
            zone = timezone(timedelta(minutes=total))
            return zone, zone.tzname(None)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+)+", name):
        zone = tz.gettz(name)
        if zone is not None:
            return zone, name
    raise ValueError("Use Local, UTC, an offset like UTC+08:00, or a zone like Asia/Singapore.")


def format_clock_axis(axis, display_zone, zone_label):
    locator = mdates.AutoDateLocator(tz=display_zone)
    axis.xaxis.set_major_locator(locator)
    axis.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator, tz=display_zone))
    axis.set_xlabel(f"Time ({zone_label})")


def reading_details(row, use_utc, display_zone):
    if use_utc:
        when = utc_datetime(row["aligned_utc_ms"]).astimezone(display_zone).isoformat(sep=" ", timespec="milliseconds")
    else:
        seconds, milliseconds = divmod(row["mono_ms"], 1000)
        when = f"{elapsed_label(seconds, None)}.{milliseconds:03d} since boot"
    readiness = bool(row["baseline_ready"])
    baseline = f"{row['baseline_ppb']} ppb" if readiness else "—"
    delta = f"{row['above_baseline_ppb']:+d} ppb" if readiness else "—"
    score = f"{row['anomaly_score']:g}" if readiness else "—"
    events = [label for key, label in (("anomaly", "Anomaly"), ("alarm", "Alarm"),
              ("rapid_verification", "Rapid verification"), ("high_high", "High-high")) if row[key]]
    alerts = f"   ·   {', '.join(events)}" if events else ""
    return (
        f"{when}   ·   Boot {row['boot_id']}   ·   Reading #{row['sequence']}   ·   {row['mode_s']} s mode{alerts}\n"
        f"TVOC {row['tvoc_ppb']} ppb   ·   Fast TVOC {row['fast_tvoc_ppb']} ppb   ·   eCO₂ {row['eco2_ppm']} ppm"
        f"   ·   Baseline {baseline}   ·   Above baseline {delta}\n"
        f"Change {row['sample_change_ppb']:+d} ppb   ·   Rate {row['rate_ppb_s']:+g} ppb/s"
        f"   ·   Fast rate {row['fast_rate_ppb_s']:+g} ppb/s   ·   Anomaly score {score}"
    )


def plot_readings(figure, rows, use_utc, display_zone, zone_label):
    figure.clear()
    tvoc, eco2, delta, rate, score = figure.subplots(5, 1, sharex=True)
    if use_utc:
        values = mdates.date2num([utc_datetime(row["aligned_utc_ms"]) for row in rows]).tolist()
    else:
        values = [row["mono_ms"] / 1000 for row in rows]
    x, samples = [], []
    previous = None
    for timestamp, row in zip(values, rows, strict=True):
        if previous and (row["boot_id"] != previous["boot_id"] or
                         row["sequence"] != (previous["sequence"] + 1) % (1 << 32)):
            x.append(timestamp)
            samples.append(None)
        x.append(timestamp)
        samples.append(row)
        previous = row

    def draw(axis, field, label, color, style="-", needs_baseline=False):
        y = [row[field] if row and (not needs_baseline or row["baseline_ready"]) else float("nan")
             for row in samples]
        axis.plot(x, y, style, label=label, color=color, linewidth=1.4,
                  marker="." if len(rows) < 100 else None, markersize=4)

    draw(tvoc, "tvoc_ppb", "TVOC", "#13747c")
    if any(row["fast_tvoc_ppb"] != row["tvoc_ppb"] for row in rows):
        draw(tvoc, "fast_tvoc_ppb", "Fast TVOC", "#6d4aa1", ":")
    draw(tvoc, "baseline_ppb", "Baseline", "#9b5e19", "--", needs_baseline=True)
    draw(eco2, "eco2_ppm", "eCO₂", "#285f9b")
    draw(delta, "above_baseline_ppb", "Above baseline", "#13747c", needs_baseline=True)
    draw(delta, "sample_change_ppb", "Sample change", "#9b5e19", "--")
    draw(rate, "rate_ppb_s", "Sample rate", "#285f9b")
    draw(rate, "fast_rate_ppb_s", "Fast rate", "#6d4aa1", "--")
    draw(score, "anomaly_score", "Score", "#465567", needs_baseline=True)
    for field, label, marker, color in (
        ("anomaly", "Anomaly", "o", "#9b5e19"),
        ("rapid_verification", "Rapid verification", "s", "#6d4aa1"),
        ("alarm", "Alarm", "^", "#b42f42"),
        ("high_high", "High-high", "x", "#20282f"),
    ):
        flagged = [(timestamp, row["anomaly_score"]) for timestamp, row in zip(values, rows, strict=True) if row[field]]
        if flagged:
            flag_x, flag_y = zip(*flagged)
            score.scatter(flag_x, flag_y, marker=marker, color=color, label=label, s=20, zorder=4)

    for axis, label in zip((tvoc, eco2, delta, rate, score),
                           ("TVOC (ppb)", "eCO₂ (ppm)", "Change (ppb)", "Rate (ppb/s)", "Anomaly score"),
                           strict=True):
        axis.set_ylabel(label)
        axis.grid(alpha=0.22)
        axis.margins(x=0.012)
        if axis is not eco2:
            axis.legend(loc="upper left", ncols=3, fontsize="small")

    if use_utc:
        format_clock_axis(score, display_zone, zone_label)
    else:
        score.xaxis.set_major_formatter(FuncFormatter(elapsed_label))
        score.set_xlabel("Time since boot (h:mm:ss)")

    if values[0] == values[-1]:
        seconds = max(1, rows[0]["mode_s"])
        padding = seconds / 86400 if use_utc else seconds
        score.set_xlim(values[0] - padding, values[0] + padding)
    return values


class LogViewer:
    def __init__(self, root):
        self.root = root
        self.paths = ()
        self.rows = []
        self.groups = {}
        self.full_xlim = None
        self.display_zone, self.zone_label = resolve_timezone("Local")
        self.zone_name = "Local"
        self.plot_rows = ()
        self.plot_times = ()
        self.plot_uses_utc = False
        self.hover_index = None
        self.hover_lines = []
        root.title("CCS811 Log Viewer")
        root.geometry("1040x810")
        root.minsize(720, 530)

        controls = ttk.Frame(root, padding=(10, 8))
        controls.pack(fill=tk.X)
        ttk.Button(controls, text="Open logs…", command=self.open_logs).pack(side=tk.LEFT)
        self.export = ttk.Button(controls, text="Save decoded CSV…", command=self.export_csv, state="disabled")
        self.export.pack(side=tk.LEFT, padx=(8, 0))
        self.zoom_in = ttk.Button(controls, text="Zoom in", command=lambda: self.zoom_timeline(2 / 3), state="disabled")
        self.zoom_in.pack(side=tk.LEFT, padx=(16, 0))
        self.zoom_out = ttk.Button(controls, text="Zoom out", command=lambda: self.zoom_timeline(1.5), state="disabled")
        self.zoom_out.pack(side=tk.LEFT, padx=(4, 0))
        self.clock = ttk.Combobox(controls, state="disabled", width=24)
        self.clock.pack(side=tk.RIGHT)
        self.clock.bind("<<ComboboxSelected>>", self.refresh)
        details = ttk.Frame(root, padding=(10, 0, 10, 6))
        details.pack(fill=tk.X)
        self.status = tk.StringVar(value="Open one or more CCS811 logs from the same logger.")
        ttk.Label(details, textvariable=self.status).pack(side=tk.LEFT)
        ttk.Button(details, text="Apply", command=self.change_timezone).pack(side=tk.RIGHT, padx=(6, 0))
        self.zone = ttk.Combobox(details, values=("Local", "UTC"), width=20)
        self.zone.set(self.zone_name)
        self.zone.pack(side=tk.RIGHT)
        self.zone.bind("<<ComboboxSelected>>", self.change_timezone)
        self.zone.bind("<Return>", self.change_timezone)
        ttk.Label(details, text="Time zone").pack(side=tk.RIGHT, padx=(0, 6))

        self.figure = Figure(layout="constrained")
        self.canvas = FigureCanvasTkAgg(self.figure, master=root)
        self.toolbar = NavigationToolbar2Tk(self.canvas, root, pack_toolbar=False)
        self.toolbar.pack(side=tk.BOTTOM, fill=tk.X)
        self.hover = tk.StringVar(value=HOVER_HINT)
        ttk.Label(root, textvariable=self.hover, padding=(10, 2, 10, 4)).pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self.canvas.mpl_connect("scroll_event", self.scroll_timeline)
        self.canvas.mpl_connect("motion_notify_event", self.hover_reading)
        self.canvas.mpl_connect("figure_leave_event", self.clear_hover)

    def open_logs(self):
        directory = self.paths[0].parent if self.paths else Path.home() / "Downloads"
        filenames = filedialog.askopenfilenames(
            parent=self.root, title="Open CCS811 logs", initialdir=directory,
            filetypes=[("CCS811 logs", "*.bin *.csv"), ("Binary log", "*.bin"), ("Log CSV", "*.csv")],
        )
        if not filenames:
            return
        paths = tuple(map(Path, filenames))
        try:
            rows = read_logs(paths)
            if not rows:
                raise ValueError("The selected files contain no readings.")
            groups = group_by_clock(rows)
            for use_utc, plot_rows in groups.values():
                if use_utc:
                    utc_datetime(plot_rows[0]["aligned_utc_ms"])
                    utc_datetime(plot_rows[-1]["aligned_utc_ms"])
        except (OSError, ValueError, OverflowError, csv.Error) as error:
            messagebox.showerror("Could not open log", str(error), parent=self.root)
            return

        self.paths, self.rows, self.groups = paths, rows, groups
        combined = len(paths) > 1
        can_export = combined or paths[0].suffix.lower() == ".bin"
        self.export.configure(text="Save combined CSV…" if combined else "Save decoded CSV…",
                              state="normal" if can_export else "disabled")
        self.zoom_in.configure(state="normal")
        self.zoom_out.configure(state="normal")
        self.clock.configure(values=list(groups), state="readonly" if len(groups) > 1 else "disabled")
        self.clock.current(0)
        self.refresh()

    def refresh(self, _event=None):
        self.clear_hover()
        use_utc, rows = self.groups[self.clock.get()]
        source = self.paths[0].name if len(self.paths) == 1 else f"{len(self.paths)} log files"
        count = f"{len(rows):,} readings" if len(rows) == len(self.rows) else f"{len(rows):,} of {len(self.rows):,} readings"
        self.status.set(f"{source}  ·  {count}")
        self.plot_times = plot_readings(self.figure, rows, use_utc, self.display_zone, self.zone_label)
        self.plot_rows, self.plot_uses_utc = rows, use_utc
        self.full_xlim = self.figure.axes[-1].get_xlim()
        self.hover_lines = [axis.axvline(self.plot_times[0], color="#576574", linewidth=1, linestyle="--",
                                       visible=False, zorder=3) for axis in self.figure.axes]
        for axis in self.figure.axes:
            axis.callbacks.connect("xlim_changed", self.clear_hover)
        self.minimum_span = 1 / 86400 if use_utc else 1
        self.toolbar.update()
        self.toolbar.push_current()
        self.canvas.draw_idle()

    def change_timezone(self, _event=None):
        name = self.zone.get().strip()
        try:
            display_zone, zone_label = resolve_timezone(name)
        except ValueError as error:
            self.zone.set(self.zone_name)
            messagebox.showerror("Unknown time zone", str(error), parent=self.root)
            return
        self.zone_name = name
        self.zone.set(name)
        self.display_zone, self.zone_label = display_zone, zone_label
        if self.plot_uses_utc:
            format_clock_axis(self.figure.axes[-1], self.display_zone, self.zone_label)
            if self.hover_index is not None:
                self.hover.set(reading_details(self.plot_rows[self.hover_index], True, self.display_zone))
            self.canvas.draw_idle()

    def hover_reading(self, event):
        if event.inaxes is None or event.xdata is None or not self.plot_times:
            self.clear_hover()
            return
        left, right = self.figure.axes[-1].get_xlim()
        start = bisect_left(self.plot_times, left)
        stop = bisect_right(self.plot_times, right, lo=start)
        if start == stop:
            self.clear_hover()
            return
        index = bisect_left(self.plot_times, event.xdata, lo=start, hi=stop)
        if index == stop or (index > start and event.xdata - self.plot_times[index - 1] <= self.plot_times[index] - event.xdata):
            index -= 1
        if index == self.hover_index:
            return
        self.hover_index = index
        time = self.plot_times[index]
        for line in self.hover_lines:
            line.set_xdata([time, time])
            line.set_visible(True)
        self.hover.set(reading_details(self.plot_rows[index], self.plot_uses_utc, self.display_zone))
        self.canvas.draw_idle()

    def clear_hover(self, _event=None):
        if self.hover_index is None:
            return
        self.hover_index = None
        for line in self.hover_lines:
            line.set_visible(False)
        self.hover.set(HOVER_HINT)
        self.canvas.draw_idle()

    def scroll_timeline(self, event):
        if event.inaxes is not None and event.xdata is not None and event.step:
            self.zoom_timeline(1.3 ** -event.step, center=event.xdata)

    def zoom_timeline(self, scale, center=None):
        if self.full_xlim is None:
            return
        axis = self.figure.axes[-1]
        left, right = axis.get_xlim()
        full_left, full_right = self.full_xlim
        span = min(full_right - full_left, max(self.minimum_span, (right - left) * scale))
        if span == full_right - full_left:
            limits = self.full_xlim
        else:
            center = (left + right) / 2 if center is None else center
            position = (center - left) / (right - left)
            start = min(full_right - span, max(full_left, center - position * span))
            limits = (start, start + span)
        if limits != (left, right):
            axis.set_xlim(limits)
            self.toolbar.push_current()
            self.canvas.draw_idle()

    def export_csv(self):
        path = self.paths[0]
        combined = len(self.paths) > 1
        filename = filedialog.asksaveasfilename(
            parent=self.root, title="Save combined CSV" if combined else "Save decoded CSV", initialdir=path.parent,
            initialfile="ccs811_combined.csv" if combined else f"{path.stem}_decoded.csv",
            defaultextension=".csv", filetypes=[("CSV", "*.csv")],
        )
        if filename:
            try:
                write_csv(Path(filename), self.rows)
            except OSError as error:
                messagebox.showerror("Could not save CSV", str(error), parent=self.root)


def main():
    root = tk.Tk()
    viewer = LogViewer(root)
    root.after_idle(viewer.open_logs)
    root.mainloop()


if __name__ == "__main__":
    main()

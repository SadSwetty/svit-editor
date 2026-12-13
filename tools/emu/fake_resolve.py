"""Емулятор DaVinci Resolve для тестів Svit Editor (без DaVinci): Media Pool, таймлайни, кліпи, маркери, доріжки
і «поблажливий» Fusion. Записує все, що поставила DaVinci-частина, — далі render.py збирає з цього прев'ю mp4."""
import json
import subprocess
from pathlib import Path


def probe(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "stream=codec_type,width,height,r_frame_rate:format=duration", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=30).stdout
        j = json.loads(out)
    except Exception:
        j = {}
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), {})
    a = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
    try:
        n, d = (v.get("r_frame_rate") or "25/1").split("/")
        fps = float(n) / float(d or 1)
    except Exception:
        fps = 25.0
    dur = float((j.get("format") or {}).get("duration") or 0)
    return {"fps": fps if 5 < fps < 241 else 25.0, "w": v.get("width", 0), "h": v.get("height", 0),
            "dur": dur, "has_video": bool(v), "has_audio": a}


class Any:
    """Поблажливий об'єкт: будь-який виклик/атрибут/індекс працює і нічого не ламає (для Fusion)."""
    def __init__(self, name="any", store=None):
        object.__setattr__(self, "_n", name)
        object.__setattr__(self, "_s", store if store is not None else {})

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any(self._n + "." + k, self._s)

    def __setattr__(self, k, v):
        self._s[self._n + "." + k] = v

    def __call__(self, *a, **kw):
        return Any(self._n + "()", self._s)

    def __getitem__(self, k):
        return Any("%s[%s]" % (self._n, k), self._s)

    def __setitem__(self, k, v):
        self._s["%s[%s]" % (self._n, k)] = v

    def __bool__(self):
        return True

    def __iter__(self):
        return iter(())

    def __float__(self):
        return 0.0

    def __int__(self):
        return 0


class Tool:
    def __init__(self, comp, typ, name):
        self.comp, self.typ, self.name, self.inputs = comp, typ, name, {}

    def SetInput(self, k, v, t=None):
        self.inputs[k] = v
        return True

    def GetInput(self, k, t=None):
        return self.inputs.get(k)

    def GetAttrs(self, *a):
        return {"TOOLS_Name": self.name, "TOOLS_RegID": self.typ}

    def SetAttrs(self, d):
        if isinstance(d, dict) and d.get("TOOLS_Name"):
            self.comp.tools.pop(self.name, None)
            self.name = d["TOOLS_Name"]
            self.comp.tools[self.name] = self
        return True

    def GetInputList(self, *a):
        return {}

    def FindMainInput(self, i):
        return Any(self.name + ".main%d" % i)

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any(self.name + "." + k, self.inputs)

    def __setattr__(self, k, v):
        if k in ("comp", "typ", "name", "inputs"):
            object.__setattr__(self, k, v)
        else:
            self.inputs[k] = v


class Comp:
    def __init__(self, name, frames):
        self.name, self.frames = name, frames
        self.tools = {}
        self.tools["MediaIn1"] = Tool(self, "MediaIn", "MediaIn1")
        self.tools["MediaOut1"] = Tool(self, "MediaOut", "MediaOut1")

    def GetToolList(self, sel=False, typ=None):
        return {i + 1: t for i, t in enumerate(t for t in self.tools.values() if typ is None or t.typ == typ)}

    def AddTool(self, typ, *a):
        n = 1
        while "%s%d" % (typ, n) in self.tools:
            n += 1
        t = Tool(self, typ, "%s%d" % (typ, n))
        self.tools[t.name] = t
        return t

    def FindTool(self, name):
        return self.tools.get(name)

    def GetAttrs(self, *a):
        return {"COMPN_RenderStart": 0.0, "COMPN_RenderEnd": float(max(1, self.frames - 1)), "COMPS_Name": self.name}

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("comp." + k)


FRAME_MODEL = "floor"


class MediaPoolItem:
    _n = 0

    def __init__(self, path=None, name=None, kind="video", fps=25.0):
        MediaPoolItem._n += 1
        self.uid = "mpi%d" % MediaPoolItem._n
        self.path = str(path) if path else ""
        self.kind = kind
        self.name = name or (Path(path).name if path else "item")
        info = probe(path) if path and kind in ("video", "audio") else {"fps": fps, "dur": 5, "w": 0, "h": 0}
        self.info = info
        self.props = {}

    def GetName(self):
        return self.name

    def GetUniqueId(self):
        return self.uid

    def GetMediaId(self):
        return self.uid

    def GetClipProperty(self, k=None):
        i = self.info
        d = {"File Path": self.path, "FPS": "%g" % i["fps"], "Frames": str(int(i["dur"] * i["fps"])),
             "Resolution": "%dx%d" % (i["w"], i["h"]) if i.get("w") else "",
             "Duration": "%.2f" % i["dur"], "Clip Name": self.name,
             "Type": {"video": "Video + Audio" if i.get("has_audio") else "Video", "audio": "Audio",
                      "still": "Still", "title": "Fusion Title"}[self.kind]}
        d.update(self.props)
        return d if k is None else d.get(k, "")

    def SetClipProperty(self, k, v):
        self.props[k] = v
        return True

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("mpi." + k)


class Folder:
    def __init__(self, name):
        self.name, self.clips, self.subs = name, [], []

    def GetName(self):
        return self.name

    def GetClipList(self):
        return list(self.clips)

    def GetSubFolderList(self):
        return list(self.subs)

    def GetIsFolderStale(self):
        return False


class TimelineItem:
    def __init__(self, tl, mpi, kind, track, start, dur, sf, ef):
        self.tl, self.mpi, self.kind, self.track = tl, mpi, kind, track
        self.start, self.dur, self.sf, self.ef = start, dur, sf, ef
        self.props, self.comps, self.lut = {}, [], None

    def GetStart(self, *a):
        return self.start

    def GetEnd(self, *a):
        return self.start + self.dur

    def GetDuration(self, *a):
        return self.dur

    def GetLeftOffset(self, *a):
        # як справжній DaVinci (журнал 12.12): у кадрах таймлайну, а не джерела
        try:
            sfps = float(self.mpi.info.get("fps") or self.tl.fps())
            return int(round(self.sf * self.tl.fps() / sfps))
        except Exception:
            return self.sf

    def GetName(self):
        return self.mpi.GetName()

    def GetMediaPoolItem(self):
        return self.mpi

    def GetTrackTypeAndIndex(self):
        return [self.kind, self.track]

    def GetUniqueId(self):
        return "ti%d" % id(self)

    def SetProperty(self, k, v=None):
        if isinstance(k, dict):
            self.props.update(k)
        else:
            self.props[k] = v
        return True

    def GetProperty(self, k=None):
        return dict(self.props) if k is None else self.props.get(k)

    def AddFusionComp(self):
        c = Comp("Composition %d" % (len(self.comps) + 1), self.dur)
        self.comps.append(c)
        return c

    def GetFusionCompNameList(self):
        return [c.name for c in self.comps]

    def GetFusionCompCount(self):
        return len(self.comps)

    def GetFusionCompByIndex(self, i):
        return self.comps[i - 1] if 0 < i <= len(self.comps) else None

    def GetFusionCompByName(self, n):
        return next((c for c in self.comps if c.name == n), None)

    def LoadFusionCompByName(self, n):
        return self.GetFusionCompByName(n)

    def DeleteFusionCompByName(self, n):
        self.comps = [c for c in self.comps if c.name != n]
        return True

    def RenameFusionCompByName(self, a, b):
        c = self.GetFusionCompByName(a)
        if c:
            c.name = b
        return bool(c)

    def ExportFusionComp(self, path, i):
        Path(path).write_text("{}", encoding="utf-8")
        return True

    def ImportFusionComp(self, path):
        c = Comp("Composition %d" % (len(self.comps) + 1), self.dur)
        self.comps.append(c)
        return c

    def SetLUT(self, node, path):
        self.lut = path
        return True

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("ti." + k)


class Timeline:
    def __init__(self, name, fps=25.0):
        self.name, self.settings = name, {"timelineFrameRate": "%g" % fps, "timelineResolutionWidth": "1080",
                                          "timelineResolutionHeight": "1920"}
        self.tracks = {"video": [[]], "audio": [[]], "subtitle": []}
        self.track_names = {}
        self.markers = {}
        self.start_frame = int(round(3600 * fps))

    def fps(self):
        return float(self.settings["timelineFrameRate"])

    def GetName(self):
        return self.name

    def SetName(self, n):
        self.name = n
        return True

    def GetUniqueId(self):
        return "tl%d" % id(self)

    def GetStartFrame(self):
        return self.start_frame

    def GetEndFrame(self):
        ends = [it.GetEnd() for kind in ("video", "audio") for tr in self.tracks[kind] for it in tr]
        return max(ends) if ends else self.start_frame

    def GetSetting(self, k=None):
        return dict(self.settings) if k is None else self.settings.get(k, "")

    def SetSetting(self, k, v):
        self.settings[k] = str(v)
        return True

    def GetTrackCount(self, kind):
        return len(self.tracks.get(kind, []))

    def AddTrack(self, kind, sub=None, *a):
        self.tracks.setdefault(kind, []).append([])
        return True

    def SetTrackName(self, kind, i, name):
        self.track_names[(kind, i)] = name
        return True

    def GetTrackName(self, kind, i):
        return self.track_names.get((kind, i), "%s %d" % (kind[0].upper(), i))

    def DeleteClips(self, items, ripple=False):
        ids = {id(x) for x in items}
        for kind in self.tracks:
            for tr in self.tracks[kind]:
                tr[:] = [x for x in tr if id(x) not in ids]
        return True

    def GetItemListInTrack(self, kind, i):
        tr = self.tracks.get(kind, [])
        return sorted(tr[i - 1], key=lambda x: x.start) if 0 < i <= len(tr) else []

    def AddMarker(self, frame, color, name, note, dur, *a):
        f = int(frame)
        if f in self.markers:
            return False
        self.markers[f] = {"color": color, "name": name, "note": note, "duration": dur}
        return True

    def GetMarkers(self):
        return dict(self.markers)

    def GetCurrentVideoItem(self):
        return None

    def GetCurrentTimecode(self):
        return "01:00:00:00"

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("tl." + k)


class MediaPool:
    def __init__(self, project):
        self.project = project
        self.root = Folder("Master")
        self.cur = self.root

    def GetRootFolder(self):
        return self.root

    def GetCurrentFolder(self):
        return self.cur

    def SetCurrentFolder(self, f):
        self.cur = f
        return True

    def AddSubFolder(self, parent, name):
        f = Folder(name)
        parent.subs.append(f)
        return f

    def GetSelectedClips(self):
        return {}

    def ImportMedia(self, paths):
        out = []
        for p in paths if isinstance(paths, (list, tuple)) else [paths]:
            if not Path(str(p)).exists():
                continue
            ext = Path(str(p)).suffix.lower()
            kind = "still" if ext in (".png", ".jpg", ".jpeg", ".tif", ".tiff") else (
                "audio" if ext in (".wav", ".mp3", ".m4a", ".aac", ".flac") else "video")
            it = MediaPoolItem(p, kind=kind, fps=self.project.fps)
            self.cur.clips.append(it)
            out.append(it)
        return out

    def CreateEmptyTimeline(self, name):
        if any(c in name for c in ':/\\*?"<>|'):     # як справжній DaVinci: мовчки не створює
            return None
        if any(t.name == name for t in self.project.timelines):
            return None
        tl = Timeline(name, self.project.fps)
        self.project.timelines.append(tl)
        self.project.current = tl
        return tl

    def AppendToTimeline(self, infos):
        tl = self.project.current
        if tl is None:
            return []
        out = []
        for info in infos if isinstance(infos, (list, tuple)) else [infos]:
            if not isinstance(info, dict):
                info = {"mediaPoolItem": info}
            mpi = info["mediaPoolItem"]
            sfps = mpi.info.get("fps") or tl.fps()
            sf = int(info.get("startFrame", 0))
            ef = int(info.get("endFrame", int(mpi.info.get("dur", 5) * sfps)))
            if mpi.kind in ("still", "title"):
                dur = ef - sf + 1
            else:
                # справжній DaVinci при різній частоті кадрів обрізає вниз (журнал 09.12: 17.51 с з 17 шматків
                # 23.976→25 лягли як 431 кадр замість 438)
                x = (ef - sf) * tl.fps() / sfps
                dur = max(1, int(round(x)) if FRAME_MODEL == "round" else int(x + 1e-9))
            track = int(info.get("trackIndex", 1))
            mt = info.get("mediaType")
            kinds = []
            if mpi.kind != "audio" and mt in (None, 1):
                kinds.append("video")
            if (mpi.kind == "audio" or mpi.info.get("has_audio")) and mt in (None, 2):
                kinds.append("audio")
            for kind in kinds:
                tr = tl.tracks[kind]
                while len(tr) < track:
                    tr.append([])
                rec = info.get("recordFrame")
                if rec is None:
                    rec = max([it.GetEnd() for it in tr[track - 1]] + [tl.start_frame])
                ti = TimelineItem(tl, mpi, kind, track, int(rec), dur, sf, ef)
                tr[track - 1].append(ti)
                out.append(ti)
        return out

    def DeleteClips(self, clips):
        return True

    def DeleteTimelines(self, tls):
        return True

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("mp." + k)


class Project:
    def __init__(self, fps=25.0):
        self.fps = fps
        self.timelines, self.current = [], None
        self.mp = MediaPool(self)

    def GetName(self):
        return "Svit емулятор"

    def GetMediaPool(self):
        return self.mp

    def GetCurrentTimeline(self):
        return self.current

    def SetCurrentTimeline(self, tl):
        self.current = tl
        return True

    def GetTimelineCount(self):
        return len(self.timelines)

    def GetTimelineByIndex(self, i):
        return self.timelines[i - 1] if 0 < i <= len(self.timelines) else None

    def GetSetting(self, k=None):
        return {"timelineFrameRate": "%g" % self.fps}.get(k, "") if k else {}

    def SetSetting(self, k, v):
        return True

    def RefreshLUTList(self):
        return True

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("project." + k)


class Resolve:
    def __init__(self, fps=25.0):
        self.project = Project(fps)
        pm = Any("pm")
        object.__setattr__(pm, "GetCurrentProject", lambda: self.project)
        self.pm = pm

    def GetProjectManager(self):
        return self.pm

    def GetProductName(self):
        return "DaVinci Resolve Studio"

    def GetVersionString(self):
        return "21.1 (емулятор)"

    def Fusion(self):
        return Any("fusion")

    def OpenPage(self, p):
        return True

    def __getattr__(self, k):
        if k.startswith("__"):
            raise AttributeError(k)
        return Any("resolve." + k)

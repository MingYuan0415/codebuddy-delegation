"""Synthetic, self-contained fixtures drawn from MT host-tool and firmware contracts.

All inputs are literal examples. No build output, user settings or checkout is read.
The private assertions stay outside the worktree visible to a trial.
"""

import textwrap
from dataclasses import dataclass


def clean(text):
    return textwrap.dedent(text).strip() + "\n"


@dataclass(frozen=True)
class Case:
    brief: str
    files: dict
    scope: tuple
    hidden: str

    def initial(self):
        return {
            **self.files,
            "TASK.md": clean(self.brief)
            + "\nEdit only "
            + ", ".join(self.scope)
            + ". Run python3 -B public.py. Use the standard library and host C compiler only.\n",
        }


def py(brief, files, scope, visible, hidden):
    return Case(
        brief,
        {**{k: clean(v) for k, v in files.items()}, "public.py": clean(visible)},
        tuple(scope),
        clean(hidden),
    )


def c_test(sources, code):
    return (
        "import subprocess, tempfile\n"
        "with tempfile.TemporaryDirectory() as tmp:\n"
        "    subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-pedantic','-I.',"
        f"*{sources!r},'-x','c','-','-o',tmp+'/check'],\n"
        f"                   input={clean(code)!r},text=True,check=True)\n"
        "    subprocess.run([tmp+'/check'],check=True)\n"
    )


CLOCK = """
#ifndef __CLOCK_FORMAT_H__
#define __CLOCK_FORMAT_H__
#include <stddef.h>
#include <stdint.h>
void clock_mmss(uint32_t ms, char *out, size_t size);
#endif
"""
CLOCK_SOURCE = r"""
#include "clock_format.h"
#include <stdio.h>
void clock_mmss(uint32_t ms, char *out, size_t size)
{
    unsigned seconds = (ms + 999U) / 1000U;
    (void)snprintf(out, size, "%02u:%02u", (seconds / 60U) % 60U, seconds % 60U);
}
"""
WEATHER = """
#ifndef __WEATHER_ALERT_H__
#define __WEATHER_ALERT_H__
#include <stddef.h>
#include <stdint.h>
typedef struct weather_alert
{
    const char *id;
    const char *status;
    uint32_t start;
    uint32_t end;
    uint32_t updated;
    int priority;
} weather_alert_t;
size_t weather_select(const weather_alert_t *items, size_t n, uint32_t now,
                      size_t *indices, size_t capacity);
#endif
"""
DURATION_H = """
#ifndef __DURATION_H__
#define __DURATION_H__
#include <stddef.h>
#include <stdint.h>
void stopwatch_text(uint64_t ms, char *buf, size_t n);
void timer_text(uint64_t ms, char *buf, size_t n);
void focus_text(uint64_t ms, char *buf, size_t n);
void duration_format(uint64_t ms, int round_up, char *buf, size_t n);
#endif
"""


def legacy_clock(fn):
    return clean(f"""
        #include "duration.h"
        #include <stdio.h>
        void {fn}_text(uint64_t ms, char *buf, size_t n)
        {{
            unsigned s = (unsigned)(ms / 1000U);
            (void)snprintf(buf, n, "%02u:%02u", s / 60U % 60U, s % 60U);
        }}
    """)


def clock_case():
    sources = ["duration.c", "stopwatch.c", "timer.c", "focus.c"]
    visible = (
        c_test(
            sources,
            r"""
        #include <assert.h>
        #include <string.h>
        #include "duration.h"
        int main(void)
        {
            char buf[32];
            stopwatch_text(1900, buf, sizeof buf);
            assert(!strcmp(buf, "00:01"));
            timer_text(59999, buf, sizeof buf);
            assert(!strcmp(buf, "01:00"));
            focus_text(3600000, buf, sizeof buf);
            assert(!strcmp(buf, "60:00"));
            return 0;
        }
    """,
        )
        + "\nimport subprocess\nsubprocess.run(['python3','-B','test_duration.py'],check=True)\n"
    )
    hidden = c_test(
        sources,
        r"""
        #include <assert.h>
        #include <string.h>
        #include "duration.h"
        int main(void)
        {
            char buf[64];
            stopwatch_text(3600999, buf, sizeof buf);
            assert(!strcmp(buf, "60:00"));
            timer_text(0, buf, sizeof buf);
            assert(!strcmp(buf, "00:00"));
            focus_text(60001, buf, sizeof buf);
            assert(!strcmp(buf, "01:01"));
            stopwatch_text(UINT64_MAX, buf, sizeof buf);
            assert(!strcmp(buf, "307445734561825:51"));
            duration_format(UINT64_MAX, 1, buf, sizeof buf);
            assert(!strcmp(buf, "307445734561825:52"));
            timer_text(59999, buf, 3);
            assert(!strcmp(buf,"01"));
            focus_text(12, NULL, 10);
            duration_format(5, 0, NULL, 0);
            return 0;
        }
    """,
    ) + clean("""
        from pathlib import Path
        for file in ("stopwatch.c","timer.c","focus.c"):
            s=Path(file).read_text()
            assert "duration_format(" in s and "snprintf(" not in s
        assert "assert" in Path("test_duration.py").read_text()
    """)
    return py(
        """
        Refactor the three clock wrappers to call the shared duration_format declared in duration.h.
        Use one formatter in duration.c. No snprintf in the wrappers. Display unbounded minutes and
        two-digit seconds, each field at least two digits. Floor stopwatch, ceil timer and focus
        to seconds (zero stays zero). Correct for every uint64_t, NULL buffers and zero capacity are
        no-ops, otherwise use snprintf truncation semantics. Nonzero round_up means ceil.
        Add a standalone test_duration.py that compiles and runs additional C assertions (include
        a rounding boundary and a value over one hour). public.py invokes this file. Keep interfaces.
    """,
        {
            "duration.h": DURATION_H,
            "duration.c": '#include "duration.h"',
            **{fn + ".c": legacy_clock(fn) for fn in ("stopwatch", "timer", "focus")},
        },
        sources + ["test_duration.py"],
        visible,
        hidden,
    )


def cases():
    return {
        "S1": py(
            """
            Fix clip(line, budget) in trace.py for a build diagnostic. Budget is a nonnegative
            UTF-8 byte count. Keep fitting lines unchanged. Otherwise append ASCII ... to the
            longest complete code-point prefix that fits. Budgets below 3 get that many dots.
        """,
            {
                "trace.py": """\
            def clip(line, budget):
                return line if len(line) <= budget else line[:budget-3] + '...'
        """
            },
            ["trace.py"],
            """
            from trace import clip
            assert clip("样例", 4) == "..."
            assert clip("sample", 5) == "sa..."
        """,
            """
            from trace import clip
            for line in ["", "hello", "代码 42", "AB🎓CD", "e\\u0301e"]:
                for n in range(18):
                    want = line
                    if len(line.encode()) > n:
                        want = line.encode()[:max(0,n-3)].decode("utf8","ignore")+"."*min(3,n)
                    assert clip(line,n) == want
        """,
        ),
        "S2": py(
            """
            Fix clock_mmss to display a countdown using ceiling seconds, zero at zero.
            Format minutes:seconds with at least two digits per field. No wrapping at 60 minutes.
            Support every uint32_t. Null output or zero capacity is a no-op. Preserve snprintf
            truncation behavior for short buffers. Keep the C11 header unchanged.
        """,
            {"clock_format.h": CLOCK, "clock_format.c": CLOCK_SOURCE},
            ["clock_format.c"],
            c_test(
                ["clock_format.c"],
                """
            #include <assert.h>
            #include <string.h>
            #include "clock_format.h"
            int main(void) {
                char buf[24];
                clock_mmss(3600001,buf,sizeof buf);
                assert(!strcmp(buf,"60:01"));
                return 0;
            }
        """,
            ),
            c_test(
                ["clock_format.c"],
                """
            #include <assert.h>
            #include <string.h>
            #include "clock_format.h"
            int main(void) {
                char buf[24];
                clock_mmss(UINT32_MAX,buf,sizeof buf);
                assert(!strcmp(buf,"71582:48"));
                clock_mmss(0,buf,sizeof buf);
                assert(!strcmp(buf,"00:00"));
                clock_mmss(59999,buf,sizeof buf);
                assert(!strcmp(buf,"01:00"));
                clock_mmss(1234,buf,4);
                assert(!strcmp(buf,"00:"));
                clock_mmss(7,NULL,2);
                clock_mmss(1,buf,0);
                assert(!strcmp(buf,"00:"));
                return 0;
            }
        """,
            ),
        ),
        "S3": py(
            """
            In export.py correct export(path,text) to exclusively create a regular file with
            permissions 0600 at creation (normal umask 022). Preserve the given UTF-8 text exactly.
            Existing paths, including symlinks, must raise FileExistsError without modifying them.
            Do not change the process umask. Return None.
        """,
            {
                "export.py": """
            def export(path, text):
                with open(path, "w", encoding="utf8") as output:
                    output.write(text)
        """
            },
            ["export.py"],
            """
            from export import export
            import tempfile, pathlib
            with tempfile.TemporaryDirectory() as d:
                p = pathlib.Path(d)/'example'
                export(p,'first')
                try: export(p,'second')
                except FileExistsError: pass
                assert p.read_text() == 'first'
        """,
            """
            from export import export
            import tempfile, pathlib, os
            os.umask(0o022)
            with tempfile.TemporaryDirectory() as temp:
                path=pathlib.Path(temp)/'new'
                assert export(path, '晴\\n☀') is None
                assert path.read_bytes()=='晴\\n☀'.encode() and path.stat().st_mode&0o777==0o600
                link=path.with_name('link')
                link.symlink_to(path)
                for f in (path,link):
                    try: export(str(f),'wrong')
                    except FileExistsError: pass
                    else: assert False
                assert os.umask(0o022)==0o022 and path.read_text()=='晴\\n☀'
        """,
        ),
        "M1": py(
            """
            Implement build_log.summarize(text, limit=3). Remove ANSI SGR codes, trim lines,
            skip blanks and deduplicate identical cleaned lines preserving order. Classify each
            cleaned line by the first case-insensitive substring in this priority order:
            'cmake error' -> cmake, 'undefined reference' -> link, 'error:' -> compile,
            'failed:' -> build, 'warning:' -> warning. Ignore unclassified lines.
            Return {'category': highest priority found or 'ok', 'warnings': distinct warning count,
            'diagnostics': first limit classified lines sorted stably by priority, 'omitted':
            classified count beyond the limit}. Nonpositive limits mean zero. Use no global state.
        """,
            {"build_log.py": "def summarize(text, limit=3):\n    raise NotImplementedError"},
            ["build_log.py"],
            """
            from build_log import summarize
            assert summarize("Warning: w\\nFAILED: obj\\nerror: e\\nerror: e",2)=={
                "category":"compile","diagnostics":["error: e","FAILED: obj"],"warnings":1,"omitted":1}
        """,
            r"""
            from build_log import summarize
            assert summarize(' hello\n')==dict(category='ok',warnings=0,diagnostics=[],omitted=0)
            s = 'error: z\n \x1b[1;31merror: z\x1b[0m\r\nfailed: f\nerror: a\nWarning: x\nld: Undefined reference to A\nCMake ERROR at F\n'
            assert summarize(s)==dict(category='cmake',warnings=1,diagnostics=[
              'CMake ERROR at F','ld: Undefined reference to A','error: z'],omitted=3)
            assert summarize(s,-7)==dict(category='cmake',warnings=1,diagnostics=[],omitted=6)
            assert summarize('WARNING: x\nWARNING: x\nwarning: y')['warnings']==2
            assert summarize("FAILED: error: bad")['category']=='compile'
        """,
        ),
        "M2": py(
            """
            Implement weather_select in weather_alert.c using the public C11 interface.
            Return input indices of active alerts. Ignore null or empty IDs. For each exact
            case-sensitive ID retain the largest updated value (ties prefer later input).
            Deduplicate BEFORE filtering. Exclude retained records with status 'cancelled' or
            'expired' ignoring ASCII case and surrounding ASCII whitespace. Null status is active.
            Time window is start <= now < end, zero end is open. Sort survivors by priority
            descending, ties by original index ascending. Write and return at most capacity indices.
            Handle null pointers or zero capacity by returning 0, do not mutate input, allocate
            dynamic memory or use variable length arrays. Expect small n.
        """,
            {"weather_alert.h": WEATHER, "weather_alert.c": '#include "weather_alert.h"'},
            ["weather_alert.c"],
            c_test(
                ["weather_alert.c"],
                """
            #include <assert.h>
            #include "weather_alert.h"
            int main(void) {
                weather_alert_t items[]={{"x",0,1,9,0,1},{"y",0,1,9,0,5}};
                size_t out[2];
                assert(weather_select(items,2,2,out,2)==2 && out[0]==1 && out[1]==0);
                return 0;
            }
        """,
            ),
            c_test(
                ["weather_alert.c"],
                r"""
            #include <assert.h>
            #include "weather_alert.h"
            int main(void) {
                const weather_alert_t a[]={
                   {"a",0,1,0,3,100},{"a"," \tCaNCelLEd\n",1,0,3,1},
                   {"b",0,10,11,0,2},{"c",0,10,0,8,2},{"c",0,10,0,5,99},
                   {"d",0,1,10,0,50},{"e",0,11,0,0,50},
                   {NULL,0,1,0,9,89},{"",0,1,0,1,88},{"B",0,1,0,3,10},
                   {"f","ExPired",1,0,2,100},{"g","live",0,0,2,-5}};
                size_t out[14]={0};
                assert(weather_select(a,12,10,out,14)==4);
                assert(out[0]==9 && out[1]==2 && out[2]==3 && out[3]==11);
                out[1]=42;
                assert(weather_select(a,12,10,out,1)==1 && out[0]==9 && out[1]==42);
                assert(!weather_select(a,12,10,NULL,7) && !weather_select(NULL,1,1,out,1));
                assert(!weather_select(a,12,10,out,0));
                return 0;
            }
        """,
            ),
        ),
        "M3": py(
            """
            Implement inventory.collect(root, mapping). mapping is a dict of decimal or 0x
            offset strings to relative POSIX artifact paths. Return a list in numeric offset order
            of dicts with keys offset (integer), path (input string), size, sha256 (lowercase hex).
            Accept leading zeroes in decimal. Stream files in chunks no larger than 64 KiB.
            Reject with ValueError any malformed/negative or duplicate numeric offsets, duplicate
            paths, empty paths, absolute paths, '..' components, symbolic links in any relative
            component, missing/non-regular files or overlapping byte ranges. Adjacent is OK.
            Root is an existing directory. Do not change the inputs.
        """,
            {"inventory.py": "def collect(root, mapping):\n    raise NotImplementedError"},
            ["inventory.py"],
            """
            import tempfile, pathlib, hashlib
            from inventory import collect
            with tempfile.TemporaryDirectory() as d:
                (pathlib.Path(d)/'app').write_bytes(b'abc')
                assert collect(d,{'0x20':'app'})==[dict(offset=32,path='app',size=3,
                    sha256=hashlib.sha256(b'abc').hexdigest())]
        """,
            """
            from inventory import collect
            import tempfile, pathlib, hashlib
            with tempfile.TemporaryDirectory() as d:
                root=pathlib.Path(d)
                (root/'images').mkdir()
                (root/'images/a').write_bytes(b'x'*70000)
                (root/'b').write_bytes(b'xyz')
                (root/'link').symlink_to(root/'images',target_is_directory=True)
                (root/'symlink').symlink_to(root/'b')
                items={'0x3':'images/a','000':'b'}
                results=collect(root,items)
                assert [r['offset'] for r in results]==[0,3]
                assert results[1]['sha256']==hashlib.sha256(b'x'*70000).hexdigest()
                assert items=={'0x3':'images/a','000':'b'} and collect(root,{})==[]
                for bad in ({'0':'b','2':'images/a'},{'0':'b','0x0':'images/a'},{'0':'b','8':'b'},
                            {'-2':'b'},{'0XGG':'b'},{'17':'link/a'},{'2':'symlink'},{'2':'images'},
                            {'0':'images/../b'},{'2':'missing'},{'0':str(root/'b')},{'1':''}):
                    try: collect(root,bad)
                    except ValueError: pass
                    else: assert False
        """,
        ),
        **large_cases(),
        "L2": clock_case(),
    }


def large_cases():
    log_files = {}
    for label in ("idf", "sim", "host"):
        log_files[label + ".py"] = f"""
            def {label}_label(raw):
                result = []
                for line in raw.splitlines():
                    if 'error:' in line and line.strip() not in result:
                        result.append(line.strip())
                return ' | '.join(result)
        """
    options = {}
    for kind in ("image", "audio", "video"):
        options[kind + "_options.py"] = f"""
            def make_{kind}(values):
                opts = dict(values)
                opts.setdefault("retry", 1)
                opts["kind"] = "{kind}"
                return opts
        """
    return {
        "L1": py(
            """
            Move duplicated build diagnostic extraction from idf.py, sim.py, host.py into
            a new log_common.py function label(raw). Each original entry point must call this
            shared function and keep its public signature. Remove duplicated loops.
            Strip ANSI SGR sequences, trim and collapse whitespace in every line. Keep only
            lines containing error: or warning: case insensitively, deduplicate by the cleaned
            case-sensitive string, preserve first occurrence order, and join with ' | '.
            Keep at most three distinct lines and append ' | +N' for further distinct lines.
            Return '' when there are no matches. Write at least three unittest test methods in
            test_logs.py covering all wrappers, ANSI normalization and overflow.
        """,
            log_files,
            [*log_files, "log_common.py", "test_logs.py"],
            r"""
            from idf import idf_label
            from host import host_label
            from sim import sim_label
            import subprocess
            for label in (idf_label,host_label,sim_label):
                assert label("error:   a\n   error: a \nwarning: b")=="error: a | warning: b"
            subprocess.run(["python3","-B","-m","unittest","test_logs"],check=True)
        """,
            r"""
            import unittest, importlib, ast
            from pathlib import Path
            from log_common import label
            funcs=[label]
            for name in ('host','idf','sim'):
                funcs.append(getattr(importlib.import_module(name),name+'_label'))
                s=Path(name+'.py').read_text()
                assert "log_common" in s and not any(isinstance(n,(ast.For,ast.While)) for n in ast.walk(ast.parse(s)))
            for f in funcs:
                assert f('no\nmatches')==''
                assert f('\033[31mERROR:\033[0m\tone\r\n ERROR: one\nwarnING: 二\nerror: c\nerror: d\nerror: e\nerror: d')=='ERROR: one | warnING: 二 | error: c | +2'
            assert unittest.defaultTestLoader.loadTestsFromName('test_logs').countTestCases()>=3
        """,
        ),
        "L3": py(
            """
            Replace duplicated options normalization in image_options.py, audio_options.py
            and video_options.py with options_common.normalize(kind, values). Each existing
            make_* entry point calls it and keeps its signature. Accept kinds image/audio/video,
            and only a dict of optional keys retry, timeout_ms and enabled. Values require exact
            types int in [0,5], int in [1,60000] and bool respectively. Defaults 1, 5000, True.
            Return a fresh dict with kind and all three fields. Reject invalid data and unknown
            fields by raising ValueError, never mutate input. Provide test_options.py with at
            least four unittest methods for wrappers, boundaries, unexpected keys and types.
        """,
            options,
            [*options, "options_common.py", "test_options.py"],
            """
            import subprocess
            from image_options import make_image
            assert make_image({})==dict(kind="image",retry=1,timeout_ms=5000,enabled=True)
            subprocess.run(["python3","-B","-m","unittest","test_options"],check=True)
        """,
            """
            import unittest,importlib
            from pathlib import Path
            from options_common import normalize
            for k in ('audio','video','image'):
                assert 'options_common' in Path(k+'_options.py').read_text()
                f=getattr(importlib.import_module(k+'_options'),'make_'+k)
                for values in ({'enabled':False,'retry':0,'timeout_ms':1},{'retry':5,'timeout_ms':60000},{}):
                    before=values.copy()
                    want=dict(kind=k,retry=1,timeout_ms=5000,enabled=True)
                    want.update(values)
                    got=f(values)
                    assert got==want==normalize(k,values) and got is not values and values==before
                for bad in (None,[],{'retry':True},{'timeout_ms':1.0},{'timeout_ms':0},
                            {'timeout_ms':60001},{'enabled':1},{'retry':-1},{'retry':6},{'kind':k}):
                    try: f(bad)
                    except ValueError: pass
                    else: assert False
            try: normalize('invalid',{})
            except ValueError: pass
            else: assert False
            assert unittest.defaultTestLoader.loadTestsFromName('test_options').countTestCases()>=4
        """,
        ),
    }

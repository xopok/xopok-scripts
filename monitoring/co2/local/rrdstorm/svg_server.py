#!/usr/bin/env python3
"""On-demand, TTL-cached, DoS-resistant SVG renderer for RRDStorm graphs.

Binds strictly to localhost behind lighttpd mod_proxy. Only serves a static
allowlist of known graph filenames, invokes /usr/bin/rrdtool directly with
shell=False, streams SVG to stdout (zero filesystem writes), and bounds CPU
and memory via per-graph TTL caching, single-flight locking, and a global
subprocess concurrency cap.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, HTTPServer
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

RRDTOOL = "/usr/bin/rrdtool"
DEFAULT_RRDDATA = "/var/lib/rrd/storj"
MAX_CONCURRENT_RENDERS = 2
RENDER_TIMEOUT_SEC = 5.0
MAX_WORKERS = 16

COMMON_GRAPH_STYLE: tuple[str, ...] = (
    "--graph-render-mode", "normal",
    "--color", "CANVAS#000000",
    "--color", "FONT#FFFFFF",
    "--color", "BACK#000000",
)

XGRID_DAY: tuple[str, ...] = ("--x-grid", "HOUR:1:DAY:1:HOUR:1:0:%H")
XGRID_WEEK: tuple[str, ...] = ("--x-grid", "HOUR:4:DAY:1:DAY:1:0:%a %d/%m")


@dataclass(frozen=True)
class GraphSpec:
    name: str
    rrd_file: str
    back: int
    title: str
    vlabel: str
    extra: tuple[str, ...]
    defs: tuple[str, ...]
    ttl: int


def _ttl_for_window(back: int) -> int:
    if back <= 14400:
        return 60
    if back <= 86400:
        return 900
    return 3600


def _build_graphs(rrddata: str) -> dict[str, GraphSpec]:
    graphs: dict[str, GraphSpec] = {}

    def add_group(
        rrd_base: str,
        vlabel: str,
        defs_tpl: tuple[str, ...],
        entries: list[tuple[str, int, str, tuple[str, ...]]],
    ) -> None:
        rrd_path = os.path.join(rrddata, f"{rrd_base}.rrd")
        resolved_defs = tuple(d.replace("{RRD}", rrd_path) for d in defs_tpl)
        for imgbase, back, title, extra in entries:
            fname = f"{imgbase}.svg"
            graphs[fname] = GraphSpec(
                name=fname,
                rrd_file=rrd_path,
                back=back,
                title=title,
                vlabel=vlabel,
                extra=extra,
                defs=resolved_defs,
                ttl=_ttl_for_window(back),
            )

    # 2: CO2, temperature and humidity (temp.rrd)
    temp_extra = (
        "--right-axis", "0.05:0",
        "--right-axis-label", "Temp/Humidity",
        "--right-axis-format", "%1.0lf",
        "--units-exponent", "0",
        "--slope-mode",
    )
    add_group(
        "temp",
        "ppm",
        (
            "DEF:ds1={RRD}:co2:AVERAGE",
            "DEF:ds1kid={RRD}:co2kid:AVERAGE",
            "DEF:ds4={RRD}:humconv:AVERAGE",
            "DEF:ds5={RRD}:tempint:AVERAGE",
            "DEF:ds5k={RRD}:tempkid:AVERAGE",
            "DEF:ds6={RRD}:humint:AVERAGE",
            "DEF:ds6k={RRD}:humkid:AVERAGE",
            "DEF:ds7={RRD}:tempout:AVERAGE",
            "DEF:ds72={RRD}:tempout2:AVERAGE",
            "DEF:ds7min={RRD}:tempout:MIN",
            "DEF:ds7max={RRD}:tempout:MAX",
            "DEF:ds8={RRD}:humout:AVERAGE",
            "CDEF:scaled_ds4=ds4,20,*",
            "CDEF:scaled_ds5=ds5,20,*",
            "CDEF:scaled_ds5k=ds5k,20,*",
            "CDEF:scaled_ds6=ds6,20,*",
            "CDEF:scaled_ds6k=ds6k,20,*",
            "CDEF:scaled_ds7=ds7,20,*",
            "CDEF:scaled_ds72=ds72,20,*",
            "CDEF:scaled_ds7min=ds7min,20,*",
            "CDEF:scaled_ds7max=ds7max,20,*",
            "CDEF:scaled_ds8=ds8,20,*",
            "AREA:1200#634d21",
            "AREA:800#495217",
            "AREA:400#3e4d3e",
            "LINE1:scaled_ds5k#FEE12B:TKid ",
            "GPRINT:ds5k:LAST:%3.1lf",
            "LINE1:scaled_ds5#a0a0a0:TInt ",
            "GPRINT:ds5:LAST:%3.1lf",
            "LINE1:scaled_ds6k#B3F2FF:HumKid ",
            "GPRINT:ds6k:LAST:%3.1lf",
            "LINE1:scaled_ds6#00ACCF:HumInt ",
            "GPRINT:ds6:LAST:%3.1lf",
            "LINE2:ds1#8B9AFE:CO2",
            r"GPRINT:ds1:LAST:%4.0lf\n",
            "LINE1:scaled_ds7#309030:TWest",
            "GPRINT:ds7:LAST:%3.1lf",
            "LINE1:scaled_ds72#FF7F00:TEast",
            "GPRINT:ds72:LAST:%3.1lf",
            "LINE1:scaled_ds8#00CF6F:HumWest",
            "GPRINT:ds8:LAST:%3.1lf",
            "LINE1:scaled_ds7min#0000FF",
            "LINE1:scaled_ds7max#ff0000",
            "LINE1:scaled_ds4#ffffff:HumConv:dashes=4,2",
            r"GPRINT:ds4:LAST:%3.1lf\n",
            "LINE2:ds1kid#a9f573:CO2Kid",
            r"GPRINT:ds1kid:LAST:%4.0lf\n",
        ),
        [
            ("temp4", 14400, "Air, last 4 hours", temp_extra),
            ("temp24", 86400, "Air, last day", XGRID_DAY + temp_extra),
            ("tempW", 604800, "Air, last week", XGRID_WEEK + temp_extra),
            ("tempM", 2678400, "Air, last month", temp_extra),
            ("tempY", 31536000, "Air, last year", temp_extra),
            ("temp4Y", 126144000, "Air, last 4 years", temp_extra),
        ],
    )

    # 3 & 9: Disk IO usage (disks.rrd and diskz.rrd share identical DEF/LINE layout)
    disk_defs = (
        "DEF:ar={RRD}:ar:AVERAGE",
        "DEF:aw={RRD}:aw:AVERAGE",
        "DEF:ars={RRD}:ars:AVERAGE",
        "DEF:aws={RRD}:aws:AVERAGE",
        "DEF:br={RRD}:cr:AVERAGE",
        "DEF:bw={RRD}:cw:AVERAGE",
        "DEF:brs={RRD}:crs:AVERAGE",
        "DEF:bws={RRD}:cws:AVERAGE",
        "DEF:sr={RRD}:br:AVERAGE",
        "DEF:sw={RRD}:bw:AVERAGE",
        "DEF:srs={RRD}:brs:AVERAGE",
        "DEF:sws={RRD}:bws:AVERAGE",
        "CDEF:nbr=br,-1,*",
        "CDEF:nbw=bw,-1,*",
        "CDEF:snbrs=brs,-1,*,2048,/,16,*",
        "CDEF:snbws=bws,-1,*,2048,/,16,*",
        "CDEF:sars=ars,2048,/,16,*",
        "CDEF:saws=aws,2048,/,16,*",
        "CDEF:arkb=ars,2,/",
        "CDEF:awkb=aws,2,/",
        "CDEF:brkb=brs,2,/",
        "CDEF:bwkb=bws,2,/",
        "CDEF:srkb=srs,2,/",
        "CDEF:swkb=sws,2,/",
        "LINE1:ar#54EC48:HDD1 \u2300 r/s",
        "GPRINT:ar:AVERAGE:%.2lf",
        "LINE1:aw#EA644A:w/s",
        "GPRINT:aw:AVERAGE:%.2lf",
        "LINE2:sars#24BC14:rK/s",
        "GPRINT:arkb:AVERAGE:%.2lf",
        "CDEF:argb=arkb,1024,/,1024,/",
        "VDEF:totargb=argb,TOTAL",
        "GPRINT:totargb:\u03a3%.2lf GiB",
        "LINE2:saws#CC3118:wK/s",
        "GPRINT:awkb:AVERAGE:%.2lf",
        "CDEF:awgb=awkb,1024,/,1024,/",
        "VDEF:totawgb=awgb,TOTAL",
        "GPRINT:totawgb:\u03a3%.2lf GiB\\n",
        "LINE1:nbr#54EC48:HDD2 \u2300 r/s",
        "GPRINT:br:AVERAGE:%.2lf",
        "LINE1:nbw#EA644A:w/s",
        "GPRINT:bw:AVERAGE:%.2lf",
        "LINE2:snbrs#24BC14:rK/s",
        "GPRINT:brkb:AVERAGE:%.2lf",
        "CDEF:brgb=brkb,1024,/,1024,/",
        "VDEF:totbrgb=brgb,TOTAL",
        "GPRINT:totbrgb:\u03a3%.2lf GiB",
        "LINE2:snbws#CC3118:wK/s",
        "GPRINT:bwkb:AVERAGE:%.2lf",
        "CDEF:bwgb=bwkb,1024,/,1024,/",
        "VDEF:totbwbb=bwgb,TOTAL",
        "GPRINT:totbwbb:\u03a3%.2lf GiB\\n",
        "GPRINT:sr:AVERAGE:SSD \u2300 r/s %.2lf",
        "GPRINT:sw:AVERAGE:w/s %.2lf",
        "GPRINT:srkb:AVERAGE:| rK/s %.2lf",
        "CDEF:srgb=srkb,1024,/,1024,/",
        "VDEF:totsrgb=srgb,TOTAL",
        "GPRINT:totsrgb:\u03a3%.2lf GiB",
        "GPRINT:swkb:AVERAGE:| wK/s %.2lf",
        "CDEF:swgb=swkb,1024,/,1024,/",
        "VDEF:totswbb=swgb,TOTAL",
        "GPRINT:totswbb:\u03a3%.2lf GiB\\n",
        "HRULE:0#FFFFFF",
    )
    disk_base_extra = ("-r", "--right-axis", "65536:0", "--right-axis-label", "B/s")
    add_group(
        "disks",
        "hdd1 <-- requests/s --> hdd2",
        disk_defs,
        [
            ("disks4", 14400, "Disks 1+2 IO usage, last 4 hours", disk_base_extra + ("--alt-y-grid",)),
            ("disks24", 86400, "Disks 1+2 IO usage, last day", ("-r",) + XGRID_DAY + disk_base_extra[1:]),
            ("disksW", 604800, "Disks 1+2 IO usage, last week", ("-r",) + XGRID_WEEK + disk_base_extra[1:]),
            ("disksM", 2678400, "Disks 1+2 IO usage, last month", disk_base_extra),
            ("disksY", 31536000, "Disks 1+2 IO usage, last year", disk_base_extra),
        ],
    )
    add_group(
        "diskz",
        "hdd3 <-- requests/s --> hdd4",
        disk_defs,
        [
            ("diskz4", 14400, "Disks 3+4 IO usage, last 4 hours", disk_base_extra + ("--alt-y-grid",)),
            ("diskz24", 86400, "Disks 3+4 IO usage, last day", ("-r",) + XGRID_DAY + disk_base_extra[1:]),
            ("diskzW", 604800, "Disks 3+4 IO usage, last week", ("-r",) + XGRID_WEEK + disk_base_extra[1:]),
            ("diskzM", 2678400, "Disks 3+4 IO usage, last month", disk_base_extra),
            ("diskzY", 31536000, "Disks 3+4 IO usage, last year", disk_base_extra),
        ],
    )

    # 6: WAN traffic (wan.rrd)
    wan_extra = ("-r", "--right-axis", "1:0", "--alt-y-grid")
    add_group(
        "wan",
        "Down <-- bytes/s --> Up",
        (
            "DEF:in={RRD}:in:AVERAGE",
            "DEF:out={RRD}:out:AVERAGE",
            "DEF:dockin={RRD}:dockout:AVERAGE",
            "DEF:dockout={RRD}:dockin:AVERAGE",
            "CDEF:nin=in,-1,*",
            "CDEF:ndockin=dockin,-1,*",
            "CDEF:lnnin=in,nin,UNKN,IF",
            "CDEF:lnndockin=dockin,ndockin,UNKN,IF",
            "CDEF:lnout=out,out,UNKN,IF",
            "CDEF:lndockout=dockout,dockout,UNKN,IF",
            "AREA:nin#CC7016",
            "AREA:ndockin#1598C3",
            "LINE1:lnnin#EC9D48",
            "LINE1:lnndockin#48C4EC",
            "AREA:out#CC7016",
            "AREA:dockout#24BC14",
            "LINE1:lnout#EC9D48",
            "LINE1:lndockout#54EC48",
            "HRULE:0#FFFFFF",
            "VDEF:totout=out,TOTAL",
            "GPRINT:totout:Uplink   %1.2lf %s",
            "VDEF:totdockout=dockout,TOTAL",
            "GPRINT:totdockout:Storj %1.2lf %s ",
            "VDEF:avgdockout=dockout,AVERAGE",
            r"GPRINT:avgdockout:(avg %1.2lf %s/s)\n",
            "VDEF:totin=in,TOTAL",
            "GPRINT:totin:Downlink %1.2lf %s",
            "VDEF:totdockin=dockin,TOTAL",
            "GPRINT:totdockin:Storj %1.2lf %s ",
            "VDEF:avgdockin=dockin,AVERAGE",
            r"GPRINT:avgdockin:(avg %1.2lf %s/s)\n",
        ),
        [
            ("wan4", 14400, "WAN traffic, last 4 hours", wan_extra),
            ("wan24", 86400, "WAN traffic, last day", wan_extra + XGRID_DAY),
            ("wanW", 604800, "WAN traffic, last week", wan_extra + XGRID_WEEK),
            ("wanM", 2678400, "WAN traffic, last month", wan_extra),
            ("wanY", 31536000, "WAN traffic, last year", wan_extra),
        ],
    )

    # 7: System health (syshealth.rrd)
    sys_extra = ("--right-axis", "1:0")
    add_group(
        "syshealth",
        "Temperature",
        (
            "DEF:tcpu={RRD}:tcpu:AVERAGE",
            "DEF:thdd={RRD}:thdd:AVERAGE",
            "DEF:tssd={RRD}:tssd:AVERAGE",
            "LINE1:tcpu#FF0000:t CPU",
            r"GPRINT:tcpu:LAST: %.2lf\n",
            "LINE1:thdd#00FF00:t HDD1",
            r"GPRINT:thdd:LAST: %.0lf\n",
            "LINE1:tssd#00ACCF:t HDD2",
            r"GPRINT:tssd:LAST: %.0lf\n",
        ),
        [
            ("syshealth4", 14400, "System temp, last 4 hours", sys_extra),
            ("syshealth24", 86400, "System temp, last day", sys_extra + XGRID_DAY),
            ("syshealthW", 604800, "System temp, last week", sys_extra + XGRID_WEEK),
            ("syshealthM", 2678400, "System temp, last month", sys_extra),
            ("syshealthY", 31536000, "System temp, last year", sys_extra),
        ],
    )

    # Legacy Storj RRDs (4: pieces, 5: hdd, 8: nodespace) still linked from 4h.html/1d.html
    pieces_extra = ("-r", "--right-axis", "1:0")
    add_group(
        "pieces",
        "Downloads <-- pieces/min --> Uploads",
        (
            "DEF:ds1={RRD}:upload:AVERAGE",
            "DEF:ds2={RRD}:uploaded:AVERAGE",
            "DEF:ds3={RRD}:uploadfailed:AVERAGE",
            "DEF:ds4={RRD}:download:AVERAGE",
            "DEF:ds5={RRD}:downloaded:AVERAGE",
            "DEF:ds6={RRD}:downloadfailed:AVERAGE",
            "DEF:ds7={RRD}:audit:AVERAGE",
            "DEF:ds8={RRD}:audited:AVERAGE",
            "DEF:ds9={RRD}:auditfailed:AVERAGE",
            "DEF:dsd={RRD}:deleted:AVERAGE",
            "CDEF:ln1=ds2,ds2,UNKN,IF",
            "CDEF:ln2=ds3,ds2,ds3,+,UNKN,IF",
            "AREA:ds2#1598C3",
            "AREA:ds3#CC7016::STACK",
            "LINE1:ln2#EC9D48",
            "LINE1:ln1#48C4EC",
            "CDEF:d=ds5",
            "CDEF:df=ds6",
            "CDEF:af=ds9",
            "CDEF:nd=d,-1,*",
            "CDEF:ndf=df,-1,*",
            "CDEF:naf=af,-1,*",
            "CDEF:lnd=d,nd,UNKN,IF",
            "CDEF:lndf=df,ndf,nd,+,UNKN,IF",
            "CDEF:lnaf=af,naf,ndf,nd,+,+,UNKN,IF",
            "AREA:nd#24BC14",
            "AREA:ndf#CC7016::STACK",
            "AREA:naf#CC3118::STACK",
            "LINE1:lndf#EC9D48",
            "LINE1:lnd#54EC48",
            "LINE1:lnaf#EA644A",
            "CDEF:nds8=ds8,ds9,+,-1,*",
            "LINE1:nds8#FFFFFF",
            "LINE1:dsd#FFFFFF",
            "HRULE:0#FFFFFF",
            "VDEF:totuploaded=ds2,TOTAL",
            "GPRINT:totuploaded:Uploaded %1.1lf %s",
            "VDEF:totupload=ds1,TOTAL",
            "GPRINT:totupload:/  %1.1lf %s;",
            "VDEF:totdownloaded=ds5,TOTAL",
            "GPRINT:totdownloaded:Downloaded %1.1lf %s",
            "VDEF:totdownload=ds4,TOTAL",
            r"GPRINT:totdownload:/  %1.1lf %s attempts\n",
        ),
        [
            ("piece4", 14400, "Storj Traffic, last 4 hours", pieces_extra + ("--alt-y-grid",)),
            ("piece24", 86400, "Storj Traffic, last day", pieces_extra + XGRID_DAY),
            ("pieceW", 604800, "Storj Traffic, last week", pieces_extra + XGRID_WEEK),
            ("pieceM", 2678400, "Storj Traffic, last month", pieces_extra),
            ("pieceY", 31536000, "Storj Traffic, last year", pieces_extra),
        ],
    )

    hdd_extra = ("-r", "--right-axis", "1:0", "--alt-y-grid")
    add_group(
        "hdd",
        "/place/storj?",
        (
            "DEF:rf={RRD}:rootfree:AVERAGE",
            "DEF:ru={RRD}:rootused:AVERAGE",
            "DEF:pf={RRD}:placefree:AVERAGE",
            "DEF:pu={RRD}:placeused:AVERAGE",
            "DEF:ps={RRD}:placestorj:AVERAGE",
            "CDEF:rfg=rf,1048576,/",
            "CDEF:rug=ru,1048576,/",
            "CDEF:pfg=pf,1048576,/",
            "CDEF:pug=pu,1048576,/",
            "CDEF:psg=ps,1048576,/",
            "CDEF:nrf=rf,-100,*",
            "CDEF:nru=ru,-100,*",
            "CDEF:lnnru=ru,nru,UNKN,IF",
            "CDEF:lnnrf=ru,nrf,nru,+,UNKN,IF",
            "GPRINT:rug:LAST:/ used %4.0lf M",
            r"GPRINT:rfg:LAST:/ free %4.0lf M\n",
            "CDEF:lnps=ps,ps,UNKN,IF",
            "CDEF:lnpu=pu,pu,UNKN,IF",
            "CDEF:lnpf=pu,pf,pu,+,UNKN,IF",
            "CDEF:puns=pu,ps,-",
            "AREA:ps#1598C3:/place?/storj? used",
            "GPRINT:psg:LAST:%4.0lf M",
            "GPRINT:pug:LAST:/place? used %4.0lf M",
            "GPRINT:pfg:LAST:/place? free %4.0lf M",
            "LINE1:ps#48C4EC",
        ),
        [
            ("hdd4", 14400, "Disk space, 4 last hours", hdd_extra),
            ("hdd24", 86400, "Disk space, last day", hdd_extra + XGRID_DAY),
            ("hddW", 604800, "Disk space, last week", hdd_extra + XGRID_WEEK),
            ("hddM", 2678400, "Disk space, last month", hdd_extra),
            ("hddY", 31536000, "Disk space, last year", hdd_extra),
        ],
    )

    ns_extra = ("--right-axis", "1:0", "--alt-y-grid")
    add_group(
        "nodespace",
        "Disk space",
        (
            "DEF:free0={RRD}:free0:AVERAGE",
            "DEF:free1={RRD}:free1:AVERAGE",
            "DEF:free2={RRD}:free2:AVERAGE",
            "CDEF:nfree0=free0,-1,*,-1,MAX",
            "CDEF:nfree1=free1,-1,*,-1,MAX",
            "CDEF:nfree2=free2,-1,*,-1,MAX",
            "CDEF:lnfree0=free0,nfree0,UNKN,IF",
            "CDEF:lnfree1=free1,nfree1,nfree0,+,UNKN,IF",
            "CDEF:lnfree2=free2,nfree2,nfree1,nfree0,+,+,UNKN,IF",
            "AREA:nfree0#24BC14",
            "AREA:nfree1#CC7016::STACK",
            "AREA:nfree2#1598C3::STACK",
            "VDEF:tot0=nfree0,TOTAL",
            "LINE1:lnfree0#54EC48:node3",
            "GPRINT:nfree0:AVERAGE:avg %1.2lf %s",
            "GPRINT:tot0:total %1.2lf %s",
            r"GPRINT:nfree0:LAST:last %1.2lf %s/s\n",
            "VDEF:tot1=nfree1,TOTAL",
            "LINE1:lnfree1#EC9D48:node1",
            "GPRINT:nfree1:AVERAGE:avg %1.2lf %s",
            "GPRINT:tot1:total %1.2lf %s",
            r"GPRINT:nfree1:LAST:last %1.2lf %s/s\n",
            "VDEF:tot2=nfree2,TOTAL",
            "LINE1:lnfree2#48C4EC:node2",
            "GPRINT:nfree2:AVERAGE:avg %1.2lf %s",
            "GPRINT:tot2:total %1.2lf %s",
            r"GPRINT:nfree2:LAST:last %1.2lf %s/s\n",
            "HRULE:0#FFFFFF",
        ),
        [
            ("nodespace4", 14400, "Free disk space per storj node, last 4 hours", ns_extra),
            ("nodespace24", 86400, "Free disk space per storj node, last day", ns_extra + XGRID_DAY),
            ("nodespaceW", 604800, "Free disk space per storj node, last week", ns_extra + XGRID_WEEK),
            ("nodespaceM", 2678400, "Free disk space per storj node, last month", ns_extra),
            ("nodespaceY", 31536000, "Free disk space per storj node, last year", ns_extra),
        ],
    )

    return graphs


PAGES: list[tuple[str, str, tuple[str, ...]]] = [
    ("temp", "CO2, temperature and humidity", ("temp4", "temp24", "tempW", "tempM", "tempY", "temp4Y")),
    ("disks", "Disks IO usage graphs", ("disks4", "disks24", "disksW", "disksM", "disksY")),
    ("pieces", "Storj Traffic graphs", ("piece4", "piece24", "pieceW", "pieceM", "pieceY")),
    ("hdd", "Disk space graphs", ("hdd4", "hdd24", "hddW", "hddM", "hddY")),
    ("wan", "WAN traffic graphs", ("wan4", "wan24", "wanW", "wanM", "wanY")),
    ("syshealth", "System health graphs", ("syshealth4", "syshealth24", "syshealthW", "syshealthM", "syshealthY")),
    ("nodespace", "Free disk space per storj node", ("nodespace4", "nodespace24", "nodespaceW", "nodespaceM", "nodespaceY")),
    ("diskz", "Disks 3+4 IO usage graphs", ("diskz4", "diskz24", "diskzW", "diskzM", "diskzY")),
]

DASHBOARDS: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "4h",
        "4 Hours dashboard",
        [
            ("temp", "temp4"),
            ("disks", "disks4"),
            ("diskz", "diskz4"),
            ("pieces", "piece4"),
            ("hdd", "hdd4"),
            ("nodespace", "nodespace4"),
            ("wan", "wan4"),
            ("syshealth", "syshealth4"),
        ],
    ),
    (
        "1d",
        "1 Day dashboard",
        [
            ("temp", "temp24"),
            ("disks", "disks24"),
            ("diskz", "diskz24"),
            ("pieces", "piece24"),
            ("hdd", "hdd24"),
            ("nodespace", "nodespace24"),
            ("wan", "wan24"),
            ("syshealth", "syshealth24"),
        ],
    ),
]


def generate_html(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    # Individual category pages
    for base, title, imgs in PAGES:
        lines = [
            f"<head><title>{title}</title>",
            "<style>body{background:white;color:black}</style></head>",
            f'<body style="background-color:black;color:lightgray"><h1>{title}</h1><center>',
        ]
        for img in imgs:
            lines.append(f'<img src="{img}.svg"><br>')
        lines.append("</center><p>RRDStorm on-demand</p></body>")
        with open(os.path.join(out_dir, f"{base}.html"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    # Timed dashboard pages (4h.html, 1d.html)
    for dash_name, dash_title, items in DASHBOARDS:
        lines = [
            f"<head><title>{dash_title}</title>",
            "<style>body{background:white;color:black}</style></head>",
            f'<body style="background-color:black;color:lightgray"><h1>{dash_title}</h1><center>',
        ]
        for page_base, img in items:
            lines.append(f'<a href="{page_base}.html"><img src="{img}.svg"></a><br>')
        lines.append("</center><p>RRDStorm on-demand</p></body>")
        with open(os.path.join(out_dir, f"{dash_name}.html"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    # Main index (storj.html)
    idx_lines = [
        "<head><title>RRDStorm</title>",
        "<style>body{background:white;color:black}</style></head>",
        "<body><h1>RRDStorm</h1><ul>",
        '<li><a href="4h.html">4 Hours dashboard</a>',
        '<li><a href="1d.html">1 Day dashboard</a>',
    ]
    for base, title, _ in PAGES:
        idx_lines.append(f'<li><a href="{base}.html">{title}</a>')
    idx_lines.append("</ul><p>RRDStorm on-demand</p></body>")
    with open(os.path.join(out_dir, "storj.html"), "w", encoding="utf-8") as f:
        f.write("\n".join(idx_lines) + "\n")


@dataclass(frozen=True)
class CacheEntry:
    body: bytes
    rendered_at: float
    last_modified: str


class GraphRenderer:
    def __init__(self, rrddata: str) -> None:
        self.graphs = _build_graphs(rrddata)
        self._cache: dict[str, CacheEntry] = {}
        self._locks: dict[str, threading.Lock] = {
            name: threading.Lock() for name in self.graphs
        }
        self._render_sem = threading.Semaphore(MAX_CONCURRENT_RENDERS)

    def get_svg(self, name: str) -> tuple[CacheEntry, int, bool] | None:
        spec = self.graphs.get(name)
        if spec is None:
            return None

        now = time.monotonic()
        entry = self._cache.get(name)
        if entry is not None:
            age = now - entry.rendered_at
            if age < spec.ttl:
                return entry, max(1, int(spec.ttl - age)), True

        with self._locks[name]:
            now = time.monotonic()
            entry = self._cache.get(name)
            if entry is not None:
                age = now - entry.rendered_at
                if age < spec.ttl:
                    return entry, max(1, int(spec.ttl - age)), True

            if not self._render_sem.acquire(timeout=10.0):
                if entry is not None:
                    return entry, 5, True
                raise TimeoutError("render queue saturated")

            try:
                body = self._render_one(spec)
            except Exception:
                if entry is not None:
                    logging.exception("rrdtool failed for %s; serving stale cache", name)
                    return entry, 5, True
                raise
            finally:
                self._render_sem.release()

            new_entry = CacheEntry(
                body=body,
                rendered_at=time.monotonic(),
                last_modified=formatdate(usegmt=True),
            )
            self._cache[name] = new_entry
            return new_entry, spec.ttl, False

    @staticmethod
    def _render_one(spec: GraphSpec) -> bytes:
        stamp = datetime.now().strftime("%H:%M")
        cmd = [
            RRDTOOL,
            "graph",
            "-",
            *spec.extra,
            *COMMON_GRAPH_STYLE,
            "-M",
            "-a", "SVG",
            "-s", f"-{spec.back}",
            "-e", "-20",
            "-w", "550",
            "-h", "240",
            "-v", spec.vlabel,
            "-t", f"{spec.title} @ {stamp}",
            *spec.defs,
        ]
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=RENDER_TIMEOUT_SEC,
            check=False,
            shell=False,
        )
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"rrdtool exited {res.returncode} for {spec.name}: {err}")
        if not res.stdout.startswith((b"<?xml", b"<svg")):
            raise RuntimeError(f"unexpected rrdtool output for {spec.name}")
        return res.stdout


class BoundedHTTPServer(HTTPServer):
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(self, server_address, handler_cls, renderer: GraphRenderer) -> None:
        super().__init__(server_address, handler_cls)
        self.renderer = renderer
        self._pool = ThreadPoolExecutor(max_workers=MAX_WORKERS)

    def process_request(self, request, client_address) -> None:
        self._pool.submit(self._handle_worker, request, client_address)

    def _handle_worker(self, request, client_address) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self) -> None:
        super().server_close()
        self._pool.shutdown(wait=False, cancel_futures=True)


class SVGRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "rrd-svg"
    sys_version = ""

    def setup(self) -> None:
        self.request.settimeout(5.0)
        super().setup()

    def log_message(self, format: str, *args) -> None:
        # Keep logs quiet on routine cache hits; errors go through logging.
        pass

    def _send_error_plain(self, code: int, msg: str) -> None:
        body = (msg + "\n").encode("ascii")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=ascii")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self, send_body: bool) -> None:
        path = urlsplit(self.path).path
        if not path.startswith("/") or "/" in path[1:]:
            self._send_error_plain(404, "Not Found")
            return
        name = path[1:]
        try:
            result = self.server.renderer.get_svg(name)
        except Exception:
            logging.exception("Failed to render %s", name)
            self._send_error_plain(503, "Service Unavailable")
            return

        if result is None:
            self._send_error_plain(404, "Not Found")
            return

        entry, max_age, cache_hit = result
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(entry.body)))
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        self.send_header("Last-Modified", entry.last_modified)
        self.send_header("X-Cache", "HIT" if cache_hit else "MISS")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.send_header("Connection", "close")
        self.end_headers()
        if send_body:
            self.wfile.write(entry.body)

    def do_GET(self) -> None:
        self._handle(send_body=True)

    def do_HEAD(self) -> None:
        self._handle(send_body=False)

    def do_POST(self) -> None:
        self._send_error_plain(405, "Method Not Allowed")

    def do_PUT(self) -> None:
        self._send_error_plain(405, "Method Not Allowed")

    def do_DELETE(self) -> None:
        self._send_error_plain(405, "Method Not Allowed")


def main() -> int:
    parser = argparse.ArgumentParser(description="On-demand RRD SVG HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18089)
    parser.add_argument("--rrddata", default=DEFAULT_RRDDATA)
    parser.add_argument("--self-test", action="store_true", help="Render every allowlisted graph once and exit")
    parser.add_argument("--generate-html", metavar="DIR", help="Generate static HTML dashboards into DIR and exit")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    if args.generate_html:
        generate_html(args.generate_html)
        logging.info("Generated HTML dashboards in %s", args.generate_html)
        return 0

    renderer = GraphRenderer(args.rrddata)

    if args.self_test:
        t0 = time.monotonic()
        ok = 0
        for name in sorted(renderer.graphs):
            res = renderer.get_svg(name)
            assert res is not None
            entry, ttl, hit = res
            assert not hit and len(entry.body) > 500
            ok += 1
        elapsed = time.monotonic() - t0
        total_bytes = sum(len(e.body) for e in renderer._cache.values())
        print(f"OK: rendered {ok} SVGs ({total_bytes / 1024:.1f} KiB) in {elapsed:.2f}s")
        return 0

    server = BoundedHTTPServer((args.host, args.port), SVGRequestHandler, renderer)

    def _stop(signum, _frame) -> None:
        logging.info("Received signal %d, shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    logging.info("Listening on %s:%d (%d graphs allowlisted)", args.host, args.port, len(renderer.graphs))
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

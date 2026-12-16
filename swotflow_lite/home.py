"""An offline, static mission poster. All artwork is drawn by Tk on resize."""
import math
import random
import sys
import tkinter as tk
from tkinter import ttk

from swotflow_lite import __version__


INK = "#081c30"
PAPER = "#fff1d2"
MINT = "#70e4d3"


def poster(canvas, width, height):
    """SWOT over a river valley. Coordinates use a 1060 x 540 drawing board."""
    canvas.delete("all")
    sx, sy = width / 1060, height / 540
    def coords(*points):
        return [v * (sx if i % 2 == 0 else sy) for i, v in enumerate(points)]
    def shape(color, *pts):
        canvas.create_polygon(*coords(*pts), fill=color, outline="")
    def line(color, *pts, weight=1):
        canvas.create_line(*coords(*pts), fill=color, width=weight)
    def box(color, *pts):
        canvas.create_rectangle(*coords(*pts), fill=color, outline="")
    def label(x, y, value, size, color=PAPER, face="Consolas", bold=False):
        if sys.platform == "darwin":
            face = "Menlo" if face == "Consolas" else "Helvetica"
        canvas.create_text(x*sx, y*sy, text=value, anchor="nw", fill=color,
                           font=(face, -max(10, int(min(sx, sy*1.17)*size)), "bold" if bold else "normal"))
    for i, tint in enumerate(("#102941", "#173953", "#23546a", "#49778a", "#b58178", "#f79463")):
        box(tint, 415, 95+i*38, 1060, 332)
    rand = random.Random(317)
    for _ in range(90):
        x, y = rand.randrange(495, 1050), rand.randrange(8, 205)
        w = rand.choice([1, 1, 1, 2])
        box("#96c2c6", x, y, x+w, y+w)
    for x, y in ((636, 55), (1014, 104), (558, 153), (932, 73)):
        line(PAPER, x-4,y,x+4,y)
        line(PAPER, x,y-4,x,y+4)
    for i in range(27):
        y = 158+7*i
        span = math.sqrt(max(0, 94**2-(y-251)**2))
        box(("#ffdc8d","#ffc470","#ff9c5e","#f47058")[min(i//7,3)], 865-span,y,865+span,y+max(2,7-i//4))
    for x, y, w in ((620,207,80),(910,217,96),(747,241,59),(825,264,165),(951,252,31)):
        box("#ffd49b",x,y,x+w,y+2)
    shape("#715268", 448,342,520,250,610,290,682,226,744,277,776,260,850,318,
          900,298,938,307,1020,220,1060,247,1060,373,448,373)
    shape("#f5b575",600,290,682,226,710,250,678,239,676,255,663,253,640,281,640,269)
    shape("#f5b575",951,294,1020,220,1046,240,1017,234,1013,247,1005,244)
    shape("#353852",455,318,548,241,641,328,715,284,777,318,815,306,858,325,922,295,
          949,305,1039,251,1060,270,1060,381,455,381)
    box("#338399",457,331,1060,540)
    shape("#67c8c0",470,352,1060,333,1060,540,470,540)
    shape("#ffe39b",823,331,902,331,840,351,917,365,769,405,944,454,767,540,665,540,863,461,735,405,879,366,807,352)
    for _ in range(120):
        x,y = rand.randrange(535,1060),rand.randrange(335,540)
        box(rand.choice(("#277c8c","#a7e1cf",PAPER)), x,y,x+rand.randrange(4,44),y+rand.choice((1,2)))
    shape("#145168",460,278,585,299,701,337,805,339,690,360,832,369,602,409,743,433,
          846,460,635,540,453,540)
    shape("#103b50",1060,280,951,321,878,349,968,371,800,400,1012,447,891,512,845,540,1060,540)
    shape("#0c293e",1060,335,979,350,1050,377,913,400,1060,422)
    shape("#0c293e",465,303,702,344,601,359,771,371,542,398,672,431,467,470)
    shape(INK, 478,428,607,406,731,442,816,459,676,495,589,540,460,540)
    shape(INK,1060,427,1031,442,1050,458,915,521,877,540,1060,540)
    line(MINT,702,361,838,369,635,408,weight=2)
    line(PAPER,887,349,966,371,817,400)
    # Twin radar swaths and curved orbital track.
    for offset in (0,86):
        pts = coords(700+offset*.13,135,710+offset*.13,136,759+offset,368,692+offset,371)
        canvas.create_polygon(*pts, fill="#7cf9ed", outline="#9deae1", stipple="gray25")
    canvas.create_line(*coords(504,202,601,152,710,115,877,80,1060,94), fill=PAPER,
                       dash=(5,6), smooth=True, width=1)
    def craft(color, *points):
        p = []
        for i in range(0,len(points),2):
            x,y = points[i:i+2]
            p.extend((708+x*.94+y*.34,115-x*.34+y*.94))
        shape(color, *p)
    craft(PAPER,-102,-3,102,-3,102,3,-102,3)
    for x in (-97,-58,22,61):
        craft(MINT,x,-17,x+36,-17,x+36,17,x,17)
        craft("#164160",x+2,-15,x+34,-15,x+34,15,x+2,15)
        for i in (9,18,27):
            craft("#549da9",x+i,-16,x+i+1,-16,x+i+1,16,x+i,16)
        craft("#549da9",x,-1,x+36,-1,x+36,1,x,1)
    craft("#ee8155",-14,-19,13,-19,18,-7,18,20,-13,20)
    craft("#ffe5a7",-14,-19,13,-19,13,12,-14,12)
    craft(INK,-10,-14,9,-14,9,-2,-10,-2)
    craft(PAPER,-3,-35,3,-35,3,33,-3,33)
    for y in (-40,31):
        craft("#ffb158",-21,y,22,y,22,y+9,-21,y+9)
    # Dark title panel follows the angle of the satellite track.
    shape(INK,0,0,542,0,466,405,553,540,0,540)
    line("#285268",44,61,420,61)
    label(44,30,"S W O T    /    M I S S I O N   D A T A",14,MINT,bold=True)
    label(40,102,"SWOTFlow",76,PAPER,"Segoe UI",True)
    label(45,206,"Surface Water and Ocean Topography",20,MINT,"Segoe UI",True)
    label(45,256,"Turn NASA water elevation data into",21,PAPER,"Segoe UI")
    label(45,287,"100 m mosaics for Earth Engine.",21,PAPER,"Segoe UI")
    label(45,349,"01   Select tiles and dates",17)
    label(45,379,"02   Build verified mosaics",17)
    label(45,409,"03   Publish and track coverage",17)
    line("#285268",44,470,420,470)
    label(45,487,f"v{__version__}    /    NATIVE UTM    /    WSE + QA",15,MINT,bold=True)


class Home(tk.Frame):
    def __init__(self, app):
        super().__init__(app.notebook, bg=INK)
        self.pending = None
        actions = tk.Frame(self, bg="#112d42")
        actions.pack(side="bottom", fill="x")
        def go(callback):
            def activate():
                app.notebook.select(app.project_page)
                callback()
            return activate
        for title, command, background, foreground in (
                ("Open project",app.open,MINT,INK), ("New project",app.new,PAPER,INK),
                ("Import checkpoint",app.transfer.import_archive,"#24465d",PAPER)):
            if sys.platform == "darwin":
                btn = ttk.Button(actions, text=title, command=go(command), padding=(12, 6))
            else:
                btn = tk.Button(actions, text=title, command=go(command), font=("Segoe UI",11,"bold"),
                                bg=background, fg=foreground, relief="flat", borderwidth=0,
                                activebackground="#ffb479", activeforeground=INK, cursor="hand2", padx=19, pady=9)
            btn.pack(side="left", padx=(18,0), pady=16)
            app.buttons.append(btn)
        self.canvas = tk.Canvas(self, highlightthickness=0, bg=INK, width=1, height=1)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self.resize)

    def resize(self, event):
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after(55, self.draw)

    def draw(self):
        self.pending = None
        poster(self.canvas, self.canvas.winfo_width(), self.canvas.winfo_height())

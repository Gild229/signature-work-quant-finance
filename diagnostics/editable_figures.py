"""Export editable SVGs by calling the archived figure functions with an SVG canvas."""
import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from reportlab.pdfbase.pdfmetrics import stringWidth

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"code"))
import build_exhibits as figs


def units(x):
    return f"{x:.6f}".rstrip("0").rstrip(".")


class SVG:
    stringWidth=staticmethod(stringWidth)

    def __init__(self, path, pagesize, invariant):
        self.path=Path(path)
        width,self.height=pagesize
        self.root=ET.Element("svg",xmlns="http://www.w3.org/2000/svg",version="1.1",
                             width=f"{width}pt",height=f"{self.height}pt",viewBox=f"0 0 {width} {self.height}")
        self.fill=self.stroke="#000000"
        self.weight="normal"
        self.size=10
        self.line_width=1

    def setTitle(self,title):
        ET.SubElement(self.root,"title").text=title

    def setFont(self,name,size):
        self.size=units(size)
        self.weight="bold" if "Bold" in name else "normal"

    def setFillColor(self,color):
        self.fill=color.hexval().replace("0x","#")

    def setStrokeColor(self,color):
        self.stroke=color.hexval().replace("0x","#")

    def setLineWidth(self,value):
        self.line_width=value

    def text(self,x,y,content,anchor):
        ET.SubElement(self.root,"text",attrib={"text-anchor":anchor,"font-family":"Helvetica, Arial, sans-serif",
                "font-weight":self.weight,"font-size":self.size,"x":units(x),"y":units(self.height-y),
                "fill":self.fill}).text=str(content)

    def drawString(self,x,y,content):
        self.text(x,y,content,"start")

    def drawCentredString(self,x,y,content):
        self.text(x,y,content,"middle")

    def drawRightString(self,x,y,content):
        self.text(x,y,content,"end")

    def line(self,x0,y0,x1,y1):
        ET.SubElement(self.root,"line",attrib={"stroke-width":units(self.line_width)},stroke=self.stroke,
                      x1=units(x0),y1=units(self.height-y0),x2=units(x1),y2=units(self.height-y1))

    def rect(self,x,y,w,h,fill,stroke):
        ET.SubElement(self.root,"rect",x=units(x),y=units(self.height-y-h),width=units(w),height=units(h),
                      stroke=self.stroke if stroke else "none",fill=self.fill if fill else "none")

    def circle(self,x,y,r,fill,stroke):
        ET.SubElement(self.root,"circle",cx=units(x),cy=units(self.height-y),r=units(r),
                      stroke=self.stroke if stroke else "none",fill=self.fill if fill else "none")

    def save(self):
        ET.indent(self.root)
        self.path.write_bytes(ET.tostring(self.root,encoding="utf-8",xml_declaration=True)+b"\n")
        print(f"Wrote {self.path}")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output",type=Path,default=Path("runs/svg"))
    args=p.parse_args()
    out=args.output
    out.mkdir(parents=True,exist_ok=True)
    ledger=figs.read_json(ROOT/"paper/ledger.json")["rows"]
    score=figs.read_json(ROOT/"paper/formal_score.json")
    reports=figs.read_json(ROOT/"paper/exhibits/H4_llm_output_diagnostics.json")
    attempts={}
    for text in (ROOT/"paper/execution_attempts.jsonl").read_text(encoding="utf-8").splitlines():
        r=json.loads(text)
        attempts[(r["method_id"],r["target_week_start_utc"])]=r["attempted"]
    if len(attempts)!=990 or len(ledger)!=90:
        raise ValueError("Unexpected ledger size")
    methods=list(score['methods'])
    if any(set(r["forecasts"])!=set(methods) for r in ledger):
        raise ValueError("Unexpected method set")
    figs.canvas=SimpleNamespace(Canvas=SVG)
    figs.loss_figure(out/"H1_weekly_and_cumulative_loss.svg",figs.loss_series(ledger,score["primary_comparison"]))
    figs.state_figure(out/"H2_status_and_output_distribution.svg",methods,ledger,attempts,reports)


if __name__=="__main__":
    main()

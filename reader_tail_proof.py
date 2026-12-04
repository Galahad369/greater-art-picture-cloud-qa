"""Generated hosted fixtures only. Compare buffered tail removal against the unchanged reader."""
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path

import make_fixtures as frozen


def change_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError("Frozen reader anchor changed: " + old[:80])
    return source.replace(old, new, 1)


def guarded_tail(source):
    """Read the original demux horizon; withhold, but do not lose, a possible suffix."""
    source=change_once(source,"int main(int argc, char **argv)",r"""
static int feed(AVCodecContext *codec, AVFrame *frame, AVPacket *p, AVRational tb,
                int w, int h, int64_t a, int64_t b, struct timings *timing) {
    return tagged_time('P', micros_floor(p->pts, tb)) < 0 || send(codec, p, timing) < 0 ||
           drain(codec, frame, tb, w, h, a, b, 0, timing) < 0 ? -1 : 0;
}

int main(int argc, char **argv)""")
    source=change_once(source,"    AVPacket *packet = NULL;",
                       "    AVPacket *packet = NULL;\n    AVPacket *held[32] = {0};\n    int nh = 0;")
    source=change_once(source,"        if (tagged_time('W',",
                       "        int guarded = params->video_delay == 0 && codec->has_b_frames == 0;\n"
                       "        int64_t last = AV_NOPTS_VALUE;\n        unsigned hold_bytes = 0;\n"
                       "        if (tagged_time('W',")
    old="""                if (pts >= end + 250000) {
                    av_packet_unref(packet);
                    break;
                }
                if (tagged_time('P', pts) < 0 || send(codec, packet, &timing) < 0 ||
                    drain(codec, frame, stream->time_base, width, height, start, end, 0, &timing) < 0) goto cleanup;"""
    new=r"""                if (packet->pts != packet->dts || packet->duration <= 0 ||
                    packet->side_data_elems || packet->flags & AV_PKT_FLAG_CORRUPT ||
                    (last != AV_NOPTS_VALUE && packet->pts <= last) ||
                    codec->has_b_frames || (nh && pts < end) ||
                    packet->size < 0 || (pts < end + 250000 && pts >= end &&
                    (nh >= 32 || (unsigned)packet->size > 4U*1024*1024 - hold_bytes))) guarded = 0;
                last = packet->pts;
                if (!guarded && nh) {
                    for (int h = 0; h < nh; h++) {
                        if (feed(codec, frame, held[h], stream->time_base, width, height, start, end, &timing) < 0) goto cleanup;
                        av_packet_free(&held[h]);
                    }
                    nh = 0; hold_bytes = 0;
                }
                if (pts >= end + 250000) {
                    av_packet_unref(packet);
                    break;
                }
                if (guarded && pts >= end) {
                    held[nh] = av_packet_clone(packet);
                    if (!held[nh]) goto cleanup;
                    nh++; hold_bytes += (unsigned)packet->size;
                } else if (feed(codec, frame, packet, stream->time_base, width, height, start, end, &timing) < 0) goto cleanup;"""
    source=change_once(source,old,new)
    # All future packets in the original horizon have now been inspected. No
    # withheld packet precedes a pending in-window packet in decode order.
    source=change_once(source,"        if (send(codec, NULL, &timing)",
                       "        for (int h = 0; h < nh; h++) av_packet_free(&held[h]);\n"
                       "        nh = 0;\n        if (send(codec, NULL, &timing)")
    return change_once(source,"    av_packet_free(&packet);",
                       "    for (int h = 0; h < nh; h++) av_packet_free(&held[h]);\n    av_packet_free(&packet);")


def compile_arm(root, name, transform):
    original=frozen.DIRECT_AVC_SOURCE
    try:
        frozen.DIRECT_AVC_SOURCE=transform(original)
        code=frozen.reuse_avc_source()
    finally:
        frozen.DIRECT_AVC_SOURCE=original
    src=root/(name+".c")
    src.write_text(code,encoding="utf-8")
    flags=shlex.split(subprocess.check_output(["pkg-config","--cflags","--libs","libavformat","libavcodec","libavutil"],text=True))
    binary=root/name
    subprocess.run(["cc","-O3","-Wall","-Wextra","-Werror","-DGA_DIRECT_AVC_LOW_CPU=1",
                    str(src),*flags,"-o",str(binary)],check=True,timeout=60)
    print("TAIL_SOURCE",name,hashlib.sha256(code.encode()).hexdigest(),flush=True)
    return binary


def fixture(root,name,bframes):
    p=root/(name+".mp4")
    opts=f"bframes={bframes}:b-adapt=0:scenecut=0:keyint=48:min-keyint=48"
    subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-nostdin",
                    "-f","lavfi","-i","testsrc2=size=1920x1080:rate=30","-frames:v","150",
                    "-an","-c:v","libx264","-threads","2","-preset","veryfast",
                    "-x264-params",opts,"-pix_fmt","yuv420p","-n",str(p)],check=True,timeout=120)
    def probe(modes,entries):
        return json.loads(subprocess.check_output(["ffprobe","-v","error","-threads","1",
                        "-select_streams","v:0",modes,"-show_entries",entries,"-of","json",str(p)]))
    packet_data=probe("-show_packets","packet=pts,dts:stream=time_base")
    frame_data=probe("-show_frames","frame=best_effort_timestamp")
    tb=Fraction(packet_data["streams"][0]["time_base"])
    def us(t): return int(int(t)*tb*1_000_000)
    stamps=[us(x["best_effort_timestamp"]) for x in frame_data["frames"]]
    packets=[(us(x["pts"]),us(x["dts"])) for x in packet_data["packets"]]
    if len(stamps)!=150 or sorted(set(stamps))!=stamps:
        raise ValueError("Generated source frame coverage differs")
    if bool(bframes)!=any(p!=d for p,d in packets):
        raise ValueError("Generated reorder class differs")
    return p,stamps,packets


def sample(binary,p,plans):
    reply=binary.parent/(binary.name+"-"+p.stem+".frames")
    line=str(len(plans))+" "+" ".join(f"{a} {b}" for a,b in plans)+"\n"
    proc=subprocess.run([str(binary),str(p),"1920","1080",str(reply)],input=line.encode(),
                        stdout=subprocess.PIPE,check=True,timeout=60)
    if proc.stdout!=b"K": raise ValueError("Incomplete native reader acknowledgement")
    windows,packets,_=frozen.read_preroll_receipt(reply.read_bytes(),plans)
    return windows,packets


def main():
    if os.environ.get("GITHUB_ACTIONS")!="true" or os.environ.get("RUNNER_ENVIRONMENT")!="github-hosted":
        raise ValueError("Use the synthetic hosted runner, not a workstation")
    with tempfile.TemporaryDirectory(prefix="ga-tail-proof-",dir=os.environ["RUNNER_TEMP"]) as tmp:
        root=Path(tmp)
        stock=compile_arm(root,"stock",lambda s:s)
        candidate=compile_arm(root,"candidate",guarded_tail)
        mutant=compile_arm(root,"unsafe",lambda s:change_once(s,"pts >= end + 250000","pts >= end"))
        for name,bframes in (("sequential",0),("reordered",3)):
            p,frames,packets=fixture(root,name,bframes)
            end=1_135_000
            if bframes:
                # Exercise a real future P packet followed by an earlier in-window B, not a label.
                end=next((v for k,(v,_) in enumerate(packets[:-6]) if 800_000<v<2_000_000 and
                          any(100_000<q<v for q,_ in packets[k+1:k+6])),None)
                if end is None: raise ValueError("No reordered counterexample generated")
            plans=[(0,end),(1_750_000,2_534_123),(3_600_000,4_999_999)]
            old,op=sample(stock,p,plans); new,np=sample(candidate,p,plans)
            missing=0; old_tail=new_tail=kept=0
            for (start,stop),(od,of),(nd,nf) in zip(plans,old,new,strict=True):
                expected=[t for t in frames if start<=t<stop]
                if list(of)!=expected or of!=nf or [t for t in od if t<stop]!=[t for t in nd if t<stop]:
                    raise ValueError("In-window native PTS/luma or the original lead-in changed")
                if bframes and od!=nd: raise ValueError("Reordered source did not receive the unchanged fallback")
                old_tail+=sum(t>=stop for t in od); new_tail+=sum(t>=stop for t in nd); kept+=len(of)
            if bframes:
                changed,_=sample(mutant,p,plans)
                missing=len(set(old[0][1])-set(changed[0][1]))
                if not missing or op!=np: raise ValueError("One-sided stop control or fallback failed")
            elif new_tail>=old_tail or np>=op:
                raise ValueError("Guard did not remove any real tail work")
            print(f"TAIL_PROOF set={name} windows={len(plans)} inWindowFrames={kept} ptsAndLumaIdentical=true "
                  f"oldTail={old_tail} newTail={new_tail} oldPackets={op} newPackets={np} unsafeMissing={missing}",flush=True)
    print("TAIL_PROOF_DONE generatedOnly=true speedMeasured=false appChanged=false",flush=True)


if __name__=="__main__":
    main()

#!/usr/bin/env python3
import argparse
import re
import sys
import shutil
import time
from pathlib import Path
from typing import List, Optional, Dict

try:
    import wexpect
except ImportError:
    sys.exit("ERROR: wexpect not installed. Run: pip install wexpect")

# --- model patterns ---
WIDE = re.compile(
    r'(Aruba|HP|HPE|Hewlett\s+Packard\s+Enterprise)\s+(.{1,160}?)(?:\s+Switch\b)?(?=[\r\n]|$)',
    re.IGNORECASE | re.DOTALL
)
SKU = re.compile(r'\b(J[A-Z]?\d{4}[A-Z]?)\b', re.IGNORECASE)

def parse_models(text: str) -> List[str]:
    out: List[str] = []
    if not text:
        return out
    for m in WIDE.finditer(text):
        mid = m.group(2)
        mid = re.sub(r'[\x00-\x1F]+', ' ', mid)
        mid = re.sub(r'\s+', ' ', mid).strip(' -:|')
        if mid and len(mid) > 2:
            out.append(f'Aruba {mid}')
    if not out:
        ms = list(SKU.finditer(text))
        if ms:
            m0 = ms[0]; sku = m0.group(0).upper()
            ctx = text[max(0, m0.start()-60): m0.end()+120]
            ctx = re.sub(r'[\x00-\x1F]+', ' ', ctx)
            ctx = re.sub(r'\s+', ' ', ctx)
            tail = ctx.split(sku, 1)[-1].strip()
            tail_words = ' '.join(tail.split()[:10])
            out.append(f'Aruba {sku} {tail_words}'.strip())
    # de-dup, keep order
    seen=set(); uniq=[]
    for x in out:
        if x not in seen:
            seen.add(x); uniq.append(x)
    return uniq

def extract_banner(raw: str) -> str:
    lines = raw.splitlines()
    banner_lines = []; in_banner=False
    for line in lines:
        if "password:" in line.lower():
            in_banner=True
            continue
        if in_banner:
            s=line.strip()
            if s.endswith("#") or s.endswith(">"):
                break
            banner_lines.append(line)
    return "\n".join(banner_lines)

def get_hostname_from_output(out: str, fallback: str) -> str:
    m = re.search(r'(?i)System Name\s*:\s*("?)([^"\r\n]+)\1', out or "")
    if m:
        hn = m.group(2).strip()
        if hn and hn.lower() not in ("switch","default"):
            return hn
    for line in (out or "").splitlines():
        s=line.strip()
        if s.endswith(">") or s.endswith("#"):
            h=s.strip("#> ").split()[0]
            if h and h.lower() not in ("switch","default"):
                return h
    return fallback

def load_hostkeys_map(csv_path: Optional[str]) -> Dict[str,str]:
    m: Dict[str,str] = {}
    if not csv_path: return m
    p=Path(csv_path)
    if not p.exists(): return m
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip(): continue
        parts=[t.strip() for t in line.split(",",1)]
        if len(parts)==2 and parts[0] and parts[1]:
            m[parts[0]] = parts[1]
    return m

def run_plink_interactive(plink: str, host: str, user: str, password: str,
                          commands: List[str], hostkey: Optional[str],
                          login_timeout: int, prompt_timeout: int,
                          cmd_timeout: int, delay_ms: int) -> str:
    """
    Interactive plink session using wexpect.
    Handles: host key prompt, keyboard-interactive password, banner press-key, paging.
    """
    args = [plink, "-ssh", "-l", user]
    if hostkey:
        args += ["-hostkey", hostkey]
    args.append(host)
    
    # Build command string, quoting the executable if it contains spaces
    if ' ' in plink:
        cmd_str = f'"{plink}"' + ' ' + ' '.join(args[1:])
    else:
        cmd_str = ' '.join(args)
    
    print(f"    [DEBUG] spawning: {cmd_str}")
    
    child = wexpect.spawn(cmd_str, timeout=login_timeout, encoding='utf-8')
    output = ""
    
    def safe_append(output, child):
        """Safely append before/after, handling when after is a type."""
        before = child.before if child.before else ""
        after = child.after if isinstance(child.after, str) else ""
        return output + before + after
    
    try:
        # 1) Host key prompt (first time)
        idx = child.expect([
            r'Store key in cache\? \(y/n',
            r'[Pp]assword:',
            r'Press any key to continue',
            r'[#>]',
            wexpect.EOF,
            wexpect.TIMEOUT
        ], timeout=login_timeout)
        
        output = safe_append(output, child)
        
        if idx == 0:  # host key
            print("    [DEBUG] answering host key prompt: y")
            child.sendline('y')
            time.sleep(delay_ms / 1000.0)
            # now expect password
            child.expect(r'[Pp]assword:', timeout=login_timeout)
            output = safe_append(output, child)
            idx = 1  # treat as password prompt
        
        # 2) Password prompt
        if idx == 1:
            print("    [DEBUG] sending password")
            child.sendline(password)
            time.sleep(delay_ms / 1000.0)
            # wait for banner or prompt
            idx2 = child.expect([
                r'Press any key to continue',
                r'[#>]',
                r'Access denied',
                wexpect.TIMEOUT
            ], timeout=prompt_timeout)
            output = safe_append(output, child)
            
            if idx2 == 2:  # access denied
                raise Exception("Authentication failed")
            elif idx2 == 0:  # banner
                idx = 2
            elif idx2 == 1:  # prompt
                idx = 3
        
        # 3) Banner "Press any key"
        if idx == 2:
            print("    [DEBUG] pressing through banner")
            child.sendline('')
            time.sleep(delay_ms / 1000.0)
            child.expect(r'[#>]', timeout=prompt_timeout)
            output = safe_append(output, child)
        
        # 4) Now at prompt, send commands
        print(f"    [DEBUG] at prompt, sending {len(commands)} commands")
        for cmd in commands:
            if not cmd.strip():
                continue
            print(f"    [DEBUG] > {cmd}")
            child.sendline(cmd)
            time.sleep(delay_ms / 1000.0)
            
            # Handle paging
            while True:
                try:
                    idx = child.expect([
                        r'-- MORE --',
                        r'[#>]',
                        wexpect.EOF,
                        wexpect.TIMEOUT
                    ], timeout=cmd_timeout)
                    output = safe_append(output, child)
                    
                    if idx == 0:  # MORE
                        child.send(' ')  # space to page
                        time.sleep(delay_ms / 1000.0)
                    elif idx == 1:  # prompt
                        break
                    elif idx == 2:  # EOF
                        print(f"    [WARN] unexpected EOF after: {cmd}")
                        return output  # return what we have
                    else:  # timeout
                        print(f"    [WARN] timeout waiting for prompt after: {cmd}")
                        break
                except wexpect.EOF:
                    print(f"    [WARN] EOF exception after: {cmd}")
                    return output
        
        # Final exit
        print("    [DEBUG] sending exit")
        child.sendline('exit')
        time.sleep(delay_ms / 1000.0)
        try:
            child.expect(wexpect.EOF, timeout=5)
            output = safe_append(output, child)
        except:
            pass
        
    finally:
        try:
            child.close()
        except:
            pass
    
    return output

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", action="append", help="IP/host (repeatable)")
    ap.add_argument("--targets-file", help="Text file, one IP/host per line")
    ap.add_argument("--stdin", action="store_true", help="Read targets from STDIN")
    ap.add_argument("-u","--username", required=True)
    ap.add_argument("-p","--password", required=True)
    ap.add_argument("--out", default="aos_s_models.txt")
    ap.add_argument("--dump-raw", action="store_true")
    ap.add_argument("--plink", default="plink.exe", help='Path to plink.exe (or name if in PATH)')
    ap.add_argument("--banner-only", action="store_true", help="Parse only banner (skip show commands)")
    ap.add_argument("--hostkey", help='One hostkey for all targets (e.g. "SHA256:...")')
    ap.add_argument("--hostkeys-file", help="CSV: ip_or_hostname,hostkey")
    ap.add_argument("--login-timeout", type=int, default=30, help="Timeout for initial login (seconds)")
    ap.add_argument("--prompt-timeout", type=int, default=15, help="Timeout waiting for prompt (seconds)")
    ap.add_argument("--cmd-timeout", type=int, default=60, help="Timeout per command (seconds)")
    ap.add_argument("--delay-ms", type=int, default=200, help="Delay between sends (milliseconds)")
    args = ap.parse_args()

    plink_path = shutil.which(args.plink) or (args.plink if Path(args.plink).exists() else None)
    if not plink_path:
        sys.exit(f"ERROR: plink not found at '{args.plink}' or in PATH.")
    print(f">>> Using plink: {plink_path}")

    targets: List[str] = []
    if args.target: targets += args.target
    if args.targets_file and Path(args.targets_file).exists():
        targets += [l.strip() for l in Path(args.targets_file).read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.stdin and not sys.stdin.isatty():
        targets += [l.strip() for l in sys.stdin.read().splitlines() if l.strip()]
    # de-dup preserve order
    seen=set(); ordered=[]
    for t in targets:
        if t not in seen:
            seen.add(t); ordered.append(t)
    targets = ordered
    if not targets:
        sys.exit("No targets. Use --target / --targets-file / --stdin.")
    print(f">>> Targets: {targets}")

    hostkeys_map = load_hostkeys_map(args.hostkeys_file)
    dump_root: Optional[Path] = None
    if args.dump_raw:
        dump_root = Path("raw_cli"); dump_root.mkdir(exist_ok=True)
        print(f">>> Raw CLI outputs will be saved to: {dump_root}/")

    if args.banner_only:
        commands = []
    else:
        commands = [
            "no paging",  # AOS-S uses "no paging" not "no page"
            "show system",
            "show version",
            "show modules",
            "show inventory",
            "show vsf detail",
        ]

    out_lines: List[str] = []

    for host in targets:
        print(f"\n=== [{host}] connecting (interactive plink) …")
        try:
            hk = args.hostkey or hostkeys_map.get(host) or hostkeys_map.get(host.split(":")[0].lower())
            raw = run_plink_interactive(
                plink_path, host, args.username, args.password, commands, hk,
                args.login_timeout, args.prompt_timeout, args.cmd_timeout, args.delay_ms
            )
            
            if dump_root:
                (dump_root / f"{host}_raw.txt").write_text(raw, encoding="utf-8")
            print(f"=== [{host}] captured {len(raw)} bytes")

            # parse banner first, then full body
            banner = extract_banner(raw)
            models = parse_models(banner)
            if not models and not args.banner_only:
                models = parse_models(raw)
            if not models:
                slim = '\n'.join([ln for ln in raw.splitlines() if any(k in ln for k in ('Switch','switch','JL','J9'))])
                models = parse_models(slim)
            if not models:
                print(f"!!! [{host}] no model lines matched")
                continue

            hostname = get_hostname_from_output(raw, fallback=host)
            is_vsf = 'vsf' in hostname.lower()
            if not is_vsf:
                models = [models[0]]

            for m in models:
                line = f"{hostname}, {m}"
                out_lines.append(line)
                print(f"=== [{host}] wrote: {line}")

        except Exception as e:
            print(f"XXX [{host}] ERROR: {e}")
            import traceback
            traceback.print_exc()
            continue

    Path(args.out).write_text("\n".join(out_lines)+("\n" if out_lines else ""), encoding="utf-8")
    print(f"\n>>> DONE. Wrote {len(out_lines)} line(s) to {args.out}")
    if dump_root:
        print(f">>> Raw CLI saved under {dump_root}/")

if __name__ == "__main__":
    main()
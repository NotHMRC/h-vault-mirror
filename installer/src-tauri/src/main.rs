// h-vault mirror installer: finds computers on the local network that accept SSH, logs in to the one you pick, copies
// the kit's source across and runs its install.sh, showing the progress.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use base64::Engine;
use color_eyre::eyre::{bail, eyre, Result, WrapErr};
use serde::Serialize;
use ssh2::{CheckResult, HashType, KnownHostFileKind, Session};
use std::io::{Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tauri::Emitter;

/// The kit's source, packed by build.rs.
const KIT: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/kit.tar.gz"));
const SETUP_PORT: u16 = 8450;

#[derive(Serialize, Clone)]
struct Host {
    ip: String,
    name: String,
    /// What the SSH server says about itself, e.g. "OpenSSH_9.2p1 Raspbian-2+deb12u3"
    banner: String,
    /// A guess from the banner: "Raspberry Pi", "Debian", "Ubuntu", "Fedora"...
    kind: String,
    /// Something already answers on the mirror's setup port
    mirror: bool,
}

fn open(ip: Ipv4Addr, port: u16, ms: u64) -> Option<TcpStream> {
    TcpStream::connect_timeout(&SocketAddr::new(IpAddr::V4(ip), port), Duration::from_millis(ms)).ok()
}

fn kind_of(banner: &str) -> &'static str {
    let b = banner.to_lowercase();
    for (k, v) in [
        ("raspbian", "Raspberry Pi"),
        ("ubuntu", "Ubuntu"),
        ("debian", "Debian"),
        ("fedora", "Fedora"),
        ("freebsd", "FreeBSD"),
        ("dropbear", "Small device (Dropbear)"),
        ("windows", "Windows"),
    ] {
        if b.contains(k) {
            return v;
        }
    }
    ""
}

fn probe(ip: Ipv4Addr) -> Option<Host> {
    let mut s = open(ip, 22, 400)?;
    s.set_read_timeout(Some(Duration::from_millis(1500))).ok();
    let mut buf = [0u8; 256];
    let n = s.read(&mut buf).unwrap_or(0);
    let banner = String::from_utf8_lossy(&buf[..n]).lines().next().unwrap_or("").trim_start_matches("SSH-2.0-").to_string();
    let name = dns_lookup::lookup_addr(&IpAddr::V4(ip)).ok().filter(|n| n != &ip.to_string()).unwrap_or_default();
    let mirror = open(ip, SETUP_PORT, 400).is_some();
    Some(Host { ip: ip.to_string(), kind: kind_of(&banner).into(), name, banner, mirror })
}

/// This computer's networks as "a.b.c" /24 prefixes: (private ones, which are scanned straight away; others, which
/// are only scanned when the user says it's their home network, since scanning a public range would probe strangers)
fn networks() -> (Vec<String>, Vec<String>) {
    let (mut private, mut public) = (Vec::new(), Vec::new());
    for i in if_addrs::get_if_addrs().unwrap_or_default() {
        // Container and VM bridges aren't the home network
        if ["podman", "docker", "veth", "br-", "virbr", "cni", "vEthernet", "vmnet", "vboxnet"].iter().any(|p| i.name.starts_with(p)) {
            continue;
        }
        let IpAddr::V4(v4) = i.ip() else { continue };
        let [a, b, c, _] = v4.octets();
        if v4.is_loopback() || v4.is_link_local() || (a == 100 && (64..128).contains(&b)) {
            continue; // 100.64/10: carrier NAT and Tailscale
        }
        let net = format!("{a}.{b}.{c}");
        let list = if v4.is_private() { &mut private } else { &mut public };
        if !list.contains(&net) {
            list.push(net);
        }
    }
    (private, public)
}

#[derive(Serialize)]
struct Scan {
    hosts: Vec<Host>,
    /// Networks this computer is on that use public addresses, not scanned: "203.0.113.x"
    skipped: Vec<String>,
}

#[tauri::command]
async fn scan(extra: Option<Vec<String>>) -> Result<Scan, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let (mut nets, public) = networks();
        let extra = extra.unwrap_or_default();
        nets.extend(public.iter().filter(|n| extra.contains(n)).cloned());
        let ips: Vec<Ipv4Addr> = nets
            .iter()
            .flat_map(|n| (1..255u8).filter_map(move |d| format!("{n}.{d}").parse().ok()))
            .collect();
        let found = Arc::new(Mutex::new(Vec::new()));
        for chunk in ips.chunks(64) {
            let threads: Vec<_> = chunk
                .iter()
                .map(|&ip| {
                    let found = found.clone();
                    std::thread::spawn(move || {
                        if let Some(h) = probe(ip) {
                            found.lock().unwrap().push(h);
                        }
                    })
                })
                .collect();
            for t in threads {
                t.join().ok();
            }
        }
        let mut hosts = found.lock().unwrap().clone();
        hosts.sort_by_key(|h| h.ip.parse::<Ipv4Addr>().map(u32::from).unwrap_or(0));
        Scan { hosts, skipped: public.into_iter().filter(|n| !extra.contains(n)).map(|n| format!("{n}.x")).collect() }
    })
    .await
    .map_err(|e| e.to_string())
}

/// "host" or "host:port" (port 22 by default) as (host, port)
fn split_port(host: &str) -> (String, u16) {
    let h = host.trim();
    match h.rsplit_once(':') {
        Some((a, p)) if !a.contains(':') => (a.to_string(), p.parse().unwrap_or(22)),
        _ => (h.trim_start_matches('[').trim_end_matches(']').to_string(), 22),
    }
}

fn connect(host: &str) -> Result<Session> {
    let (h, port) = split_port(host);
    let addr = if h.contains(':') { format!("[{h}]:{port}") } else { format!("{h}:{port}") };
    let tcp = std::net::ToSocketAddrs::to_socket_addrs(&addr)
        .wrap_err("couldn't find that address")?
        .find_map(|a| TcpStream::connect_timeout(&a, Duration::from_secs(8)).ok())
        .ok_or_else(|| eyre!("couldn't connect to {addr}"))?;
    let mut s = Session::new()?;
    s.set_tcp_stream(tcp);
    // Every step has a time limit, so a stalled connection becomes an error instead of a frozen window; only the
    // install itself (which can be quiet for half an hour on a Pi Zero) lifts it, see install_on
    s.set_timeout(30_000);
    s.handshake().wrap_err("SSH handshake failed")?;
    Ok(s)
}

#[derive(Serialize)]
struct HostKey {
    /// Like OpenSSH prints it: SHA256:...
    fingerprint: String,
    /// "known" (matches your known_hosts), "changed" (DOES NOT match), or "new"
    status: String,
}

fn fingerprint(s: &Session) -> Result<String> {
    let h = s.host_key_hash(HashType::Sha256).ok_or_else(|| eyre!("no host key"))?;
    Ok(format!("SHA256:{}", base64::engine::general_purpose::STANDARD_NO_PAD.encode(h)))
}

fn known_status(s: &Session, host: &str) -> String {
    let (Some((key, _)), Ok(mut kh), Some(home)) = (s.host_key(), s.known_hosts(), dirs::home_dir()) else {
        return "new".into();
    };
    if kh.read_file(&home.join(".ssh/known_hosts"), KnownHostFileKind::OpenSSH).is_err() {
        return "new".into();
    }
    let (h, port) = split_port(host);
    match kh.check_port(&h, port, key) {
        CheckResult::Match => "known",
        CheckResult::Mismatch => "changed",
        _ => "new",
    }
    .into()
}

#[tauri::command]
async fn host_key(host: String) -> Result<HostKey, String> {
    tauri::async_runtime::spawn_blocking(move || -> Result<HostKey> {
        let s = connect(&host)?;
        Ok(HostKey { fingerprint: fingerprint(&s)?, status: known_status(&s, &host) })
    })
    .await
    .map_err(|e| e.to_string())?
    .map_err(|e| format!("{e:#}"))
}

/// Logs in with the password, or (without one) with ssh-agent or your usual key files.
fn login(s: &Session, user: &str, password: &str) -> Result<()> {
    if !password.is_empty() && s.userauth_password(user, password).is_ok() {
        return Ok(());
    }
    if s.userauth_agent(user).is_ok() {
        return Ok(());
    }
    if let Some(home) = dirs::home_dir() {
        for k in ["id_ed25519", "id_ecdsa", "id_rsa"] {
            let p = home.join(".ssh").join(k);
            if p.exists() && s.userauth_pubkey_file(user, None, &p, None).is_ok() {
                return Ok(());
            }
        }
    }
    bail!("the username or password wasn't accepted")
}

fn run(s: &Session, cmd: &str, stdin: &[u8], mut line: impl FnMut(&str)) -> Result<i32> {
    let mut ch = s.channel_session()?;
    ch.exec(cmd)?;
    ch.write_all(stdin)?;
    ch.send_eof()?;
    let mut buf = [0u8; 8192];
    let mut pending = Vec::new();
    loop {
        let n = match ch.read(&mut buf) {
            Ok(n) => n,
            // Quiet for a while (keepalive interval): check the connection is still there, then keep waiting
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut && s.keepalive_send().is_ok() => continue,
            Err(e) => return Err(e.into()),
        };
        if n == 0 {
            break;
        }
        pending.extend_from_slice(&buf[..n]);
        while let Some(i) = pending.iter().position(|&b| b == b'\n' || b == b'\r') {
            let l: Vec<u8> = pending.drain(..=i).collect();
            let l = String::from_utf8_lossy(&l[..l.len() - 1]).to_string();
            if !l.trim().is_empty() {
                line(&l);
            }
        }
    }
    if !pending.is_empty() {
        line(&String::from_utf8_lossy(&pending));
    }
    ch.wait_close()?;
    Ok(ch.exit_status()?)
}

fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}

fn install_on(log: &dyn Fn(&str), host: &str, user: &str, password: &str, expected: &str) -> Result<String> {
    let s = connect(host)?;
    if fingerprint(&s)? != expected {
        bail!("the computer's fingerprint changed since you checked it; stopped");
    }
    login(&s, user, password)?;
    log("Logged in. Copying the installer across...");
    // A fresh private directory each run: a fixed name in /tmp could be pre-made by someone else on the computer
    let mut dir = String::new();
    let code = run(&s, "mktemp -d /tmp/h-vault-mirror-installer.XXXXXXXX", b"", |l| {
        if !l.trim().is_empty() {
            dir = l.trim().to_string();
        }
    })?;
    // Checked before it goes into a shell command: /tmp/h-vault-mirror-installer. then letters and digits only
    let valid = dir.strip_prefix("/tmp/h-vault-mirror-installer.")
        .is_some_and(|r| !r.is_empty() && r.chars().all(|c| c.is_ascii_alphanumeric()));
    if code != 0 || !valid {
        bail!("couldn't make a work folder on the computer (is there free space in /tmp?)");
    }
    let code = run(&s, &format!("tar -xzf - -C {dir}"), KIT, log)?;
    if code != 0 {
        bail!("couldn't copy the files across (is there free space in /tmp?)");
    }
    let script = format!("env HVM_YES=1 HVM_SOURCE={dir}/src sh {dir}/src/install.sh");
    let (cmd, input) = if user == "root" {
        (format!("{script} 2>&1"), String::new())
    } else if password.is_empty() {
        (format!("sudo -n {script} 2>&1"), String::new())
    } else {
        (format!("sudo -S -p '' {script} 2>&1"), format!("{password}\n"))
    };
    log("Running the installer (it can take a few minutes; up to half an hour on a Pi Zero)...");
    // podman build can print nothing for half an hour: no time limit now, but a keepalive every 30 s (which shows up
    // as a time-out in run(), which sends it and carries on) notices if the computer goes away
    s.set_timeout(0);
    s.set_keepalive(true, 30);
    let code = run(&s, &format!("sh -c {} ; r=$?; rm -rf {dir}; exit $r", sh_quote(&cmd)), input.as_bytes(), log)?;
    if code != 0 {
        bail!("the installer stopped with an error (code {code}); see the log above");
    }
    Ok(format!("http://{}:{SETUP_PORT}/", split_port(host).0))
}

#[tauri::command]
async fn install(app: tauri::AppHandle, host: String, user: String, password: String, fingerprint: String) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let log = |l: &str| {
            app.emit("log", l.to_string()).ok();
        };
        install_on(&log, &host, &user, &password, &fingerprint)
    })
        .await
        .map_err(|e| e.to_string())?
        .map_err(|e| format!("{e:#}"))
}

/// Without the window: `hvm-installer --scan`, or `hvm-installer --install HOST[:PORT] USER` (password, if any, in
/// HVM_PASSWORD). The host key is shown and must match your known_hosts or be confirmed by HVM_FINGERPRINT.
fn cli(args: &[String]) -> Result<()> {
    match args {
        [flag, rest @ ..] if flag == "--scan" => {
            let extra = rest.iter().map(|n| n.trim_end_matches(".x").to_string()).collect();
            let r = tauri::async_runtime::block_on(scan(Some(extra))).map_err(|e| eyre!(e))?;
            for n in r.skipped {
                println!("(not scanned, public addresses: {n}; add it to look there too)");
            }
            for h in r.hosts {
                println!("{}\t{}\t{}\t{}{}", h.ip, h.name, h.kind, h.banner, if h.mirror { "\t(mirror here)" } else { "" });
            }
            Ok(())
        }
        [flag, host, user] if flag == "--install" => {
            let s = connect(host)?;
            let fp = fingerprint(&s)?;
            let status = known_status(&s, host);
            drop(s);
            println!("host key {fp} ({status})");
            if status == "changed" {
                bail!("host key doesn't match known_hosts");
            }
            if status == "new" && std::env::var("HVM_FINGERPRINT").ok().as_deref() != Some(fp.as_str()) {
                bail!("new host: check the fingerprint, then set HVM_FINGERPRINT={fp}");
            }
            let pw = std::env::var("HVM_PASSWORD").unwrap_or_default();
            let url = install_on(&|l: &str| println!("{l}"), host, user, &pw, &fp)?;
            println!("done: {url}");
            Ok(())
        }
        _ => bail!("usage: hvm-installer [--scan [a.b.c.x ...] | --install HOST[:PORT] USER]"),
    }
}

fn main() {
    color_eyre::install().ok();
    let args: Vec<String> = std::env::args().skip(1).collect();
    if !args.is_empty() {
        if let Err(e) = cli(&args) {
            eprintln!("error: {e:#}");
            std::process::exit(1);
        }
        return;
    }
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![scan, host_key, install])
        .run(tauri::generate_context!())
        .expect("couldn't start the installer");
}

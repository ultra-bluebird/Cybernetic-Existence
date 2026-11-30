// SPDX-License-Identifier: MIT OR Apache-2.0
//! Reachability prober for a foreground-only peer-to-peer node.
//!
//! Probe mode (run on a public host):
//!   reachability-prober --mode probe --phone-id <PEER_ID> \
//!       --relay-addr /ip4/<RELAY_IP>/udp/<PORT>/quic-v1/p2p/<RELAY_PEER_ID> \
//!       --listen /ip4/0.0.0.0/udp/4001/quic-v1 --external-addr /ip4/<THIS_HOST_IP>/udp/4001/quic-v1 \
//!       --out-dir ./prober-logs --label phone-1
//!
//! Listen mode (a stand-in for the phone, to test the prober first):
//!   reachability-prober --mode listen --relay-addr <same relay address> --key-file ./listener.key
//!
//! Output: <out-dir>/direct/prober-direct.jsonl and <out-dir>/relay/prober-relay.jsonl. Analyze each folder
//! separately with ios/tools/node_reachability_tool.py, because the two probe kinds answer different questions.

use std::error::Error;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::net::IpAddr;
use std::path::{Path as FsPath, PathBuf};
use std::process::ExitCode;
use std::str::FromStr;
use std::time::Duration;

use libp2p::futures::StreamExt;
use libp2p::identity::Keypair;
use libp2p::multiaddr::Protocol;
use libp2p::swarm::dial_opts::{DialOpts, PeerCondition};
use libp2p::swarm::{DialError, NetworkBehaviour, SwarmEvent};
use libp2p::{dcutr, identify, noise, ping, relay, yamux, Multiaddr, PeerId, Swarm, SwarmBuilder};
use serde_json::{json, Value};
use tokio::time::{timeout_at, Instant};

const USAGE: &str = "usage: reachability-prober --mode probe|listen --relay-addr <multiaddr with /p2p/RELAY_ID>
  probe mode also needs: --phone-id <peer id>
  optional: --listen <multiaddr> (default /ip4/0.0.0.0/udp/4001/quic-v1)
            --external-addr <multiaddr> (repeatable; public addresses of this host)
            --phone-addr <multiaddr> (repeatable; known direct QUIC addresses of the phone)
            --out-dir <dir> (default ./prober-logs)   --key-file <file> (default ./prober.key)
            --label <text> (default phone-1)          --cycles <n> (default 0 = run until Ctrl-C)
            --interval-secs <n> (default 30, minimum 5)
            --direct-timeout-secs <n> (default 10)    --relay-timeout-secs <n> (default 20)
            --dcutr-timeout-secs <n> (default 25)";

#[derive(NetworkBehaviour)]
struct Behaviour {
    relay_client: relay::client::Behaviour,
    identify: identify::Behaviour,
    ping: ping::Behaviour,
    dcutr: dcutr::Behaviour,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Path {
    None,
    Direct,
    Relayed,
    HolePunched,
}

impl Path {
    fn as_str(self) -> &'static str {
        match self {
            Path::None => "none",
            Path::Direct => "direct",
            Path::Relayed => "relayed",
            Path::HolePunched => "holepunched",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Upgrade {
    NotAttempted,
    Upgraded,
    Failed,
}

impl Upgrade {
    fn as_str(self) -> &'static str {
        match self {
            Upgrade::NotAttempted => "not_attempted",
            Upgrade::Upgraded => "upgraded",
            Upgrade::Failed => "failed",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Outcome {
    success: bool,
    path: Path,
    upgrade: Upgrade,
    error_kind: &'static str,
}

/// Maps what happened on the relay attempt to the fields written to the log.
fn classify_relay_outcome(relayed: bool, dcutr_ok: Option<bool>) -> Outcome {
    match (relayed, dcutr_ok) {
        (false, _) => Outcome { success: false, path: Path::None, upgrade: Upgrade::NotAttempted, error_kind: "dial_failed" },
        (true, Some(true)) => Outcome { success: true, path: Path::HolePunched, upgrade: Upgrade::Upgraded, error_kind: "" },
        (true, Some(false)) => Outcome { success: true, path: Path::Relayed, upgrade: Upgrade::Failed, error_kind: "dcutr_failed" },
        (true, None) => Outcome { success: true, path: Path::Relayed, upgrade: Upgrade::Failed, error_kind: "dcutr_timeout" },
    }
}

fn classify_dial_error(error: &DialError) -> &'static str {
    match error {
        DialError::NoAddresses => "no_addresses",
        DialError::Transport(_) => "transport",
        DialError::WrongPeerId { .. } => "wrong_peer_id",
        DialError::Aborted => "aborted",
        DialError::Denied { .. } => "denied",
        _ => "other",
    }
}

fn shorten(text: &str) -> String {
    text.chars().take(160).collect()
}

fn is_probably_public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            let octets = v4.octets();
            let shared_space = octets[0] == 100 && (octets[1] & 0xC0) == 64;
            !(v4.is_private()
                || v4.is_loopback()
                || v4.is_link_local()
                || v4.is_unspecified()
                || v4.is_broadcast()
                || v4.is_documentation()
                || shared_space)
        }
        IpAddr::V6(v6) => {
            let segments = v6.segments();
            let documentation = segments[0] == 0x2001 && segments[1] == 0x0db8;
            !(v6.is_loopback() || v6.is_unspecified() || v6.is_unique_local() || v6.is_unicast_link_local() || documentation)
        }
    }
}

/// Keeps only public QUIC addresses that are not relay circuits.
fn public_quic_address(addr: &Multiaddr) -> Option<Multiaddr> {
    let mut ip: Option<IpAddr> = None;
    let mut quic = false;
    for protocol in addr.iter() {
        match protocol {
            Protocol::Ip4(v4) => ip = Some(IpAddr::V4(v4)),
            Protocol::Ip6(v6) => ip = Some(IpAddr::V6(v6)),
            Protocol::QuicV1 => quic = true,
            Protocol::P2pCircuit => return None,
            _ => {}
        }
    }
    match ip {
        Some(ip) if quic && is_probably_public(ip) => Some(addr.clone()),
        _ => None,
    }
}

fn peer_id_of(addr: &Multiaddr) -> Option<PeerId> {
    addr.iter()
        .filter_map(|protocol| match protocol {
            Protocol::P2p(id) => Some(id),
            _ => None,
        })
        .last()
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Probe,
    Listen,
}

struct Config {
    mode: Mode,
    phone: Option<PeerId>,
    relay_addr: Multiaddr,
    relay: PeerId,
    listen: Multiaddr,
    external: Vec<Multiaddr>,
    phone_addrs: Vec<Multiaddr>,
    out_dir: PathBuf,
    key_file: PathBuf,
    label: String,
    interval: Duration,
    direct_timeout: Duration,
    relay_timeout: Duration,
    dcutr_timeout: Duration,
    cycles: u64,
}

fn flag_value<'a>(args: &'a [String], flag: &str) -> Option<&'a str> {
    args.iter().position(|a| a == flag).and_then(|i| args.get(i + 1)).map(String::as_str)
}

fn flag_values(args: &[String], flag: &str) -> Vec<String> {
    args.windows(2).filter(|w| w[0] == flag).map(|w| w[1].clone()).collect()
}

fn flag_number(args: &[String], flag: &str, default: u64) -> Result<u64, String> {
    match flag_value(args, flag) {
        Some(text) => text.parse::<u64>().map_err(|_| format!("{flag} needs a whole number")),
        None => Ok(default),
    }
}

fn parse_addr(text: &str, flag: &str) -> Result<Multiaddr, String> {
    Multiaddr::from_str(text).map_err(|e| format!("{flag}: {e}"))
}

impl Config {
    fn from_args(args: &[String]) -> Result<Config, String> {
        let mode = match flag_value(args, "--mode").unwrap_or("probe") {
            "probe" => Mode::Probe,
            "listen" => Mode::Listen,
            other => return Err(format!("--mode must be probe or listen, got {other}")),
        };
        let relay_addr = parse_addr(flag_value(args, "--relay-addr").ok_or("--relay-addr is required")?, "--relay-addr")?;
        let relay = peer_id_of(&relay_addr).ok_or("--relay-addr must end with /p2p/<relay peer id>")?;
        let phone = match flag_value(args, "--phone-id") {
            Some(text) => Some(PeerId::from_str(text).map_err(|e| format!("--phone-id: {e}"))?),
            None => None,
        };
        if mode == Mode::Probe && phone.is_none() {
            return Err("--phone-id is required in probe mode".to_string());
        }
        let listen = parse_addr(flag_value(args, "--listen").unwrap_or("/ip4/0.0.0.0/udp/4001/quic-v1"), "--listen")?;
        let external = flag_values(args, "--external-addr").iter().map(|t| parse_addr(t, "--external-addr")).collect::<Result<Vec<_>, _>>()?;
        let phone_addrs = flag_values(args, "--phone-addr").iter().map(|t| parse_addr(t, "--phone-addr")).collect::<Result<Vec<_>, _>>()?;
        let interval = flag_number(args, "--interval-secs", 30)?;
        if interval < 5 {
            return Err("--interval-secs must be at least 5".to_string());
        }
        Ok(Config {
            mode,
            phone,
            relay_addr,
            relay,
            listen,
            external,
            phone_addrs,
            out_dir: PathBuf::from(flag_value(args, "--out-dir").unwrap_or("./prober-logs")),
            key_file: PathBuf::from(flag_value(args, "--key-file").unwrap_or("./prober.key")),
            label: shorten(flag_value(args, "--label").unwrap_or("phone-1")),
            interval: Duration::from_secs(interval),
            direct_timeout: Duration::from_secs(flag_number(args, "--direct-timeout-secs", 10)?),
            relay_timeout: Duration::from_secs(flag_number(args, "--relay-timeout-secs", 20)?),
            dcutr_timeout: Duration::from_secs(flag_number(args, "--dcutr-timeout-secs", 25)?),
            cycles: flag_number(args, "--cycles", 0)?,
        })
    }
}

struct Ctx {
    phone: PeerId,
    relay: PeerId,
    relay_connected: bool,
    relay_identified: bool,
    learned: Vec<Multiaddr>,
    direct_up: Option<Instant>,
    relayed_up: Option<Instant>,
    dcutr: Option<(Instant, Result<(), String>)>,
    dial_error: Option<(&'static str, String)>,
}

impl Ctx {
    fn new(phone: PeerId, relay: PeerId) -> Ctx {
        Ctx { phone, relay, relay_connected: false, relay_identified: false, learned: Vec::new(),
              direct_up: None, relayed_up: None, dcutr: None, dial_error: None }
    }

    fn reset_attempt(&mut self) {
        self.direct_up = None;
        self.relayed_up = None;
        self.dcutr = None;
        self.dial_error = None;
    }

    fn on_event(&mut self, event: SwarmEvent<BehaviourEvent>) {
        match event {
            SwarmEvent::ConnectionEstablished { peer_id, endpoint, .. } => {
                if peer_id == self.phone {
                    if endpoint.is_relayed() {
                        self.relayed_up.get_or_insert_with(Instant::now);
                    } else {
                        self.direct_up.get_or_insert_with(Instant::now);
                    }
                } else if peer_id == self.relay {
                    self.relay_connected = true;
                }
            }
            SwarmEvent::ConnectionClosed { peer_id, num_established, .. } => {
                if peer_id == self.relay && num_established == 0 {
                    self.relay_connected = false;
                    self.relay_identified = false;
                }
            }
            SwarmEvent::OutgoingConnectionError { peer_id, error, .. } => {
                if peer_id == Some(self.phone) {
                    self.dial_error.get_or_insert_with(|| (classify_dial_error(&error), shorten(&error.to_string())));
                }
            }
            SwarmEvent::Behaviour(BehaviourEvent::Identify(identify::Event::Received { peer_id, info, .. })) => {
                if peer_id == self.relay {
                    self.relay_identified = true;
                } else if peer_id == self.phone {
                    for addr in info.listen_addrs {
                        if let Some(candidate) = public_quic_address(&addr) {
                            if !self.learned.contains(&candidate) && self.learned.len() < 16 {
                                self.learned.push(candidate);
                            }
                        }
                    }
                }
            }
            SwarmEvent::Behaviour(BehaviourEvent::Dcutr(event)) => {
                if event.remote_peer_id == self.phone {
                    let result = event.result.map(|_| ()).map_err(|e| shorten(&e.to_string()));
                    self.dcutr.get_or_insert((Instant::now(), result));
                }
            }
            _ => {}
        }
    }
}

/// Processes swarm events until `done` is true or the deadline passes. Returns whether `done` held.
async fn pump(swarm: &mut Swarm<Behaviour>, ctx: &mut Ctx, deadline: Instant, done: impl Fn(&Ctx) -> bool) -> bool {
    loop {
        if done(ctx) {
            return true;
        }
        match timeout_at(deadline, swarm.select_next_some()).await {
            Ok(event) => ctx.on_event(event),
            Err(_) => return done(ctx),
        }
    }
}

#[derive(Clone, Copy)]
enum Kind {
    Direct,
    Relay,
}

struct Logs {
    direct: File,
    relay: File,
    label: String,
}

fn open_append(path: &FsPath) -> std::io::Result<File> {
    OpenOptions::new().create(true).append(true).open(path)
}

fn now_stamp() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true)
}

impl Logs {
    fn open(dir: &FsPath, label: &str) -> std::io::Result<Logs> {
        fs::create_dir_all(dir.join("direct"))?;
        fs::create_dir_all(dir.join("relay"))?;
        Ok(Logs {
            direct: open_append(&dir.join("direct").join("prober-direct.jsonl"))?,
            relay: open_append(&dir.join("relay").join("prober-relay.jsonl"))?,
            label: label.to_string(),
        })
    }

    fn write(&mut self, kind: Kind, value: Value) {
        let file = match kind {
            Kind::Direct => &mut self.direct,
            Kind::Relay => &mut self.relay,
        };
        if let Err(error) = writeln!(file, "{value}") {
            eprintln!("log write failed: {error}");
        }
        let _ = file.flush();
    }

    fn dial(&mut self, kind: Kind, success: bool, path: Path, upgrade: Upgrade, latency_ms: Option<u64>, error_kind: &str, detail: &str) {
        let record = json!({
            "wallClock": now_stamp(),
            "event": "dial",
            "result": if success { "success" } else { "fail" },
            "path": path.as_str(),
            "upgrade": upgrade.as_str(),
            "latencyMs": latency_ms,
            "errorKind": error_kind,
            "detail": detail,
            "target": self.label,
        });
        self.write(kind, record);
    }

    fn skip(&mut self, kind: Kind, reason: &str) {
        let record = json!({ "wallClock": now_stamp(), "event": "skip", "reason": reason, "target": self.label });
        self.write(kind, record);
    }
}

async fn ensure_relay(swarm: &mut Swarm<Behaviour>, ctx: &mut Ctx, config: &Config) {
    if ctx.relay_connected && ctx.relay_identified {
        return;
    }
    if !swarm.is_connected(&ctx.relay) {
        if let Err(error) = swarm.dial(config.relay_addr.clone()) {
            eprintln!("cannot dial the relay: {error}");
            return;
        }
    }
    let deadline = Instant::now() + Duration::from_secs(15);
    pump(swarm, ctx, deadline, |c| c.relay_connected && c.relay_identified).await;
}

async fn settle(swarm: &mut Swarm<Behaviour>, ctx: &mut Ctx, millis: u64) {
    let deadline = Instant::now() + Duration::from_millis(millis);
    pump(swarm, ctx, deadline, |_| false).await;
}

async fn direct_attempt(swarm: &mut Swarm<Behaviour>, ctx: &mut Ctx, config: &Config, logs: &mut Logs) {
    let mut addresses = config.phone_addrs.clone();
    for learned in &ctx.learned {
        if !addresses.contains(learned) {
            addresses.push(learned.clone());
        }
    }
    addresses.truncate(8);
    if addresses.is_empty() {
        logs.skip(Kind::Direct, "no_candidate_address");
        return;
    }
    let _ = swarm.disconnect_peer_id(ctx.phone);
    settle(swarm, ctx, 300).await;
    ctx.reset_attempt();
    let started = Instant::now();
    let options = DialOpts::peer_id(ctx.phone).addresses(addresses).condition(PeerCondition::Always).build();
    if let Err(error) = swarm.dial(options) {
        logs.dial(Kind::Direct, false, Path::None, Upgrade::NotAttempted, None, classify_dial_error(&error), &shorten(&error.to_string()));
        return;
    }
    pump(swarm, ctx, started + config.direct_timeout, |c| c.direct_up.is_some() || c.dial_error.is_some()).await;
    if let Some(at) = ctx.direct_up {
        logs.dial(Kind::Direct, true, Path::Direct, Upgrade::NotAttempted, Some((at - started).as_millis() as u64), "", "");
    } else if let Some((kind, detail)) = ctx.dial_error.clone() {
        logs.dial(Kind::Direct, false, Path::None, Upgrade::NotAttempted, None, kind, &detail);
    } else {
        logs.dial(Kind::Direct, false, Path::None, Upgrade::NotAttempted, None, "timeout", "");
    }
    let _ = swarm.disconnect_peer_id(ctx.phone);
    settle(swarm, ctx, 300).await;
}

async fn relay_attempt(swarm: &mut Swarm<Behaviour>, ctx: &mut Ctx, config: &Config, logs: &mut Logs) {
    let _ = swarm.disconnect_peer_id(ctx.phone);
    settle(swarm, ctx, 300).await;
    ctx.reset_attempt();
    let circuit = config.relay_addr.clone().with(Protocol::P2pCircuit).with(Protocol::P2p(ctx.phone));
    let started = Instant::now();
    if let Err(error) = swarm.dial(circuit) {
        logs.dial(Kind::Relay, false, Path::None, Upgrade::NotAttempted, None, classify_dial_error(&error), &shorten(&error.to_string()));
        return;
    }
    pump(swarm, ctx, started + config.relay_timeout, |c| c.relayed_up.is_some() || c.dial_error.is_some()).await;
    let relayed_at = ctx.relayed_up;
    if let Some(connected) = relayed_at {
        pump(swarm, ctx, Instant::now() + config.dcutr_timeout, |c| c.dcutr.is_some()).await;
        let dcutr_ok = ctx.dcutr.as_ref().map(|(_, result)| result.is_ok());
        let outcome = classify_relay_outcome(true, dcutr_ok);
        let detail = match &ctx.dcutr {
            Some((at, Ok(()))) => format!("holePunchMs={}", (*at - connected).as_millis()),
            Some((_, Err(message))) => message.clone(),
            None => String::new(),
        };
        logs.dial(Kind::Relay, outcome.success, outcome.path, outcome.upgrade, Some((connected - started).as_millis() as u64), outcome.error_kind, &detail);
    } else {
        let outcome = classify_relay_outcome(false, None);
        let (kind, detail) = ctx.dial_error.clone().unwrap_or(("timeout", String::new()));
        logs.dial(Kind::Relay, outcome.success, outcome.path, outcome.upgrade, None, kind, &detail);
    }
    let _ = swarm.disconnect_peer_id(ctx.phone);
    settle(swarm, ctx, 300).await;
}

async fn run_cycle(swarm: &mut Swarm<Behaviour>, ctx: &mut Ctx, config: &Config, logs: &mut Logs) {
    let started = Instant::now();
    ensure_relay(swarm, ctx, config).await;
    direct_attempt(swarm, ctx, config, logs).await;
    relay_attempt(swarm, ctx, config, logs).await;
    pump(swarm, ctx, started + config.interval, |_| false).await;
}

fn load_or_create_keypair(path: &FsPath) -> Result<Keypair, Box<dyn Error>> {
    if let Ok(bytes) = fs::read(path) {
        return Ok(Keypair::from_protobuf_encoding(&bytes)?);
    }
    let keypair = Keypair::generate_ed25519();
    let bytes = keypair.to_protobuf_encoding()?;
    write_private_file(path, &bytes)?;
    Ok(keypair)
}

#[cfg(unix)]
fn write_private_file(path: &FsPath, bytes: &[u8]) -> std::io::Result<()> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut file = OpenOptions::new().write(true).create_new(true).mode(0o600).open(path)?;
    file.write_all(bytes)
}

#[cfg(not(unix))]
fn write_private_file(path: &FsPath, bytes: &[u8]) -> std::io::Result<()> {
    let mut file = OpenOptions::new().write(true).create_new(true).open(path)?;
    file.write_all(bytes)
}

fn build_swarm(keypair: Keypair) -> Result<Swarm<Behaviour>, Box<dyn Error>> {
    let swarm = SwarmBuilder::with_existing_identity(keypair)
        .with_tokio()
        .with_quic()
        .with_relay_client(noise::Config::new, yamux::Config::default)?
        .with_behaviour(|key, relay_client| Behaviour {
            relay_client,
            identify: identify::Behaviour::new(identify::Config::new("/reachability-prober/0.1".to_string(), key.public())),
            ping: ping::Behaviour::new(ping::Config::new()),
            dcutr: dcutr::Behaviour::new(key.public().to_peer_id()),
        })?
        .with_swarm_config(|c| c.with_idle_connection_timeout(Duration::from_secs(3600)))
        .build();
    Ok(swarm)
}

async fn run_prober(mut swarm: Swarm<Behaviour>, config: &Config) -> Result<(), Box<dyn Error>> {
    let phone = config.phone.ok_or("--phone-id is required in probe mode")?;
    let mut logs = Logs::open(&config.out_dir, &config.label)?;
    let mut ctx = Ctx::new(phone, config.relay);
    let mut completed = 0u64;
    loop {
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {
                eprintln!("stopping");
                return Ok(());
            }
            _ = run_cycle(&mut swarm, &mut ctx, config, &mut logs) => {}
        }
        completed += 1;
        if config.cycles != 0 && completed >= config.cycles {
            return Ok(());
        }
    }
}

async fn run_listener(mut swarm: Swarm<Behaviour>, config: &Config) -> Result<(), Box<dyn Error>> {
    swarm.dial(config.relay_addr.clone())?;
    let mut circuit_requested = false;
    loop {
        tokio::select! {
            _ = tokio::signal::ctrl_c() => return Ok(()),
            event = swarm.select_next_some() => match event {
                SwarmEvent::NewListenAddr { address, .. } => eprintln!("listening on {address}"),
                SwarmEvent::ConnectionEstablished { peer_id, endpoint, .. } => {
                    eprintln!("connected {peer_id} relayed={}", endpoint.is_relayed());
                }
                SwarmEvent::Behaviour(BehaviourEvent::Identify(identify::Event::Received { peer_id, .. })) => {
                    if peer_id == config.relay && !circuit_requested {
                        circuit_requested = true;
                        swarm.listen_on(config.relay_addr.clone().with(Protocol::P2pCircuit))?;
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::RelayClient(event)) => eprintln!("relay client: {event:?}"),
                SwarmEvent::Behaviour(BehaviourEvent::Dcutr(event)) => eprintln!("dcutr: {event:?}"),
                _ => {}
            }
        }
    }
}

async fn run() -> Result<(), Box<dyn Error>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.iter().any(|a| a == "--help" || a == "-h") {
        println!("{USAGE}");
        return Ok(());
    }
    let config = Config::from_args(&args).map_err(|e| format!("{e}\n\n{USAGE}"))?;
    let keypair = load_or_create_keypair(&config.key_file)?;
    eprintln!("local peer id: {}", keypair.public().to_peer_id());
    let mut swarm = build_swarm(keypair)?;
    swarm.listen_on(config.listen.clone())?;
    for address in &config.external {
        swarm.add_external_address(address.clone());
    }
    match config.mode {
        Mode::Probe => run_prober(swarm, &config).await,
        Mode::Listen => run_listener(swarm, &config).await,
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    match run().await {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("error: {error}");
            ExitCode::from(1)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reserved_ipv4_ranges_are_not_public() {
        for text in ["10.1.2.3", "192.168.0.5", "127.0.0.1", "169.254.1.1", "100.64.0.1", "192.0.2.1"] {
            assert!(!is_probably_public(text.parse().unwrap()), "{text}");
        }
        assert!(is_probably_public("8.8.8.8".parse().unwrap()));
    }

    #[test]
    fn reserved_ipv6_ranges_are_not_public() {
        for text in ["::1", "fd00::1", "fe80::1", "2001:db8::1"] {
            assert!(!is_probably_public(text.parse().unwrap()), "{text}");
        }
        assert!(is_probably_public("2606:4700::1111".parse().unwrap()));
    }

    #[test]
    fn only_public_quic_addresses_are_kept() {
        let keep: Multiaddr = "/ip6/2606:4700::1111/udp/4001/quic-v1".parse().unwrap();
        assert!(public_quic_address(&keep).is_some());
        for text in ["/ip4/10.0.0.2/udp/4001/quic-v1", "/ip4/8.8.8.8/tcp/4001", "/ip4/8.8.8.8/udp/4001/quic-v1/p2p-circuit"] {
            let addr: Multiaddr = text.parse().unwrap();
            assert!(public_quic_address(&addr).is_none(), "{text}");
        }
    }

    #[test]
    fn relay_outcomes_follow_the_table() {
        assert_eq!(classify_relay_outcome(false, None).path, Path::None);
        assert_eq!(classify_relay_outcome(true, Some(true)).upgrade, Upgrade::Upgraded);
        assert_eq!(classify_relay_outcome(true, Some(false)).error_kind, "dcutr_failed");
        assert_eq!(classify_relay_outcome(true, None).error_kind, "dcutr_timeout");
    }

    #[test]
    fn shorten_limits_length() {
        assert_eq!(shorten(&"x".repeat(500)).chars().count(), 160);
    }
}

#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    fn relay_outcome_is_consistent() {
        let relayed: bool = kani::any();
        let dcutr_ok: Option<bool> = kani::any();
        let outcome = classify_relay_outcome(relayed, dcutr_ok);
        assert_eq!(outcome.success, relayed);
        assert_eq!(outcome.path == Path::None, !relayed);
        if outcome.upgrade == Upgrade::Upgraded {
            assert!(outcome.path == Path::HolePunched);
        }
        if !relayed {
            assert!(outcome.upgrade == Upgrade::NotAttempted);
        }
    }
}

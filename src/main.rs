use std::{env, io, io::{Read, Write}, path::PathBuf, process};
use notify::{Watcher, RecursiveMode, EventKind};

fn watch(root: &std::path::Path) -> Result<(), Box<dyn std::error::Error>> {
    // Exit when the parent closes the pipe, including crashes.
    std::thread::spawn(|| {
        let mut b = [0u8; 1];
        while matches!(io::stdin().read(&mut b), Ok(n) if n > 0) {}
        process::exit(0);
    });
    let (tx, rx) = std::sync::mpsc::sync_channel::<()>(1);
    let mut watcher = notify::recommended_watcher(move |event: notify::Result<notify::Event>| {
        if event.map(|e| !matches!(e.kind, EventKind::Access(_))).unwrap_or(true) {
            let _ = tx.try_send(());
        }
    })?;
    watcher.watch(root, RecursiveMode::Recursive)?;
    let stdout = io::stdout();
    let mut out = stdout.lock();
    writeln!(out, "ready")?;
    out.flush()?;
    while rx.recv().is_ok() {
        writeln!(out, "change")?;
        out.flush()?;
    }
    Ok(())
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = env::args_os().skip(1);
    let command = args.next().ok_or("Usage: schoolhub-scan scan PATH [WORKERS]")?;
    if command == "classify" {
        if args.next().is_some() { return Err("Unexpected arguments".into()); }
        let [base, local, remote]: [schoolhub_scan::FileMap; 3] = serde_json::from_reader(io::stdin().lock())?;
        serde_json::to_writer(io::stdout().lock(), &schoolhub_scan::core::classify(&base,&local,&remote))?;
        return Ok(());
    }
    let root = PathBuf::from(args.next().ok_or("Missing root")?);
    if command == "watch" {
        if args.next().is_some() { return Err("Usage: schoolhub-scan watch PATH".into()); }
        return watch(&root);
    }
    if command != "scan" && command != "scan-selected" { return Err("Unknown command".into()); }
    let workers = match args.next() {
        Some(n) => n.to_str().ok_or("Invalid worker count")?.parse::<usize>()?,
        None => std::thread::available_parallelism().map(|n| n.get()).unwrap_or(1).min(4),
    };
    if args.next().is_some() || !(1..=8).contains(&workers) {
        return Err("Expected 1–8 workers".into());
    }
    let files = if command == "scan-selected" {
        let paths: Vec<String> = serde_json::from_reader(io::stdin().lock())?;
        schoolhub_scan::core::selected(&root, &paths, workers)?
    } else { schoolhub_scan::scan(&root, workers)? };
    serde_json::to_writer(io::stdout().lock(), &files)?;
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        process::exit(1);
    }
}

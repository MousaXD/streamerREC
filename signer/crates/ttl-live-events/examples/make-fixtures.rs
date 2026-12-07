//! Optional export of the same deterministic synthetic fixtures used by tests.
//! No capture inputs are accepted; normal tests generate bytes in memory.

#[path = "../tests/support/mod.rs"]
mod support;

use std::{env, fs, io::Write, path::PathBuf};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = env::args().skip(1);
    let out_dir = PathBuf::from(
        args.next()
            .ok_or("usage: make-fixtures <output-directory>")?,
    );
    if args.next().is_some() {
        return Err("capture input is not supported; use synthetic fixtures only".into());
    }
    // A new directory avoids overwriting any existing (possibly private) data.
    fs::create_dir(&out_dir)?;
    for name in support::NAMES {
        let bytes = support::fixture(name);
        fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(out_dir.join(name))?
            .write_all(&bytes)?;
        println!("{name}  ({} bytes)", bytes.len());
    }
    Ok(())
}

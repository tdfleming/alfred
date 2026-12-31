use std::sync::Mutex;

use serde::{Deserialize, Serialize};
use sysinfo::System;

const BYTES_PER_GIB: f64 = 1_073_741_824.0;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct TelemetrySnapshot {
    pub cpu_percent: f32,
    pub ram_used_gb: f64,
    pub ram_total_gb: f64,
    pub battery_percent: Option<f32>,
}

pub struct TelemetryCollector {
    system: Mutex<System>,
}

impl Default for TelemetryCollector {
    fn default() -> Self {
        Self::new()
    }
}

impl TelemetryCollector {
    pub fn new() -> Self {
        let mut system = System::new();
        system.refresh_cpu_usage();
        system.refresh_memory();
        Self {
            system: Mutex::new(system),
        }
    }

    pub fn snapshot(&self) -> TelemetrySnapshot {
        let (cpu_percent, ram_used_gb, ram_total_gb) = {
            let mut system = match self.system.lock() {
                Ok(guard) => guard,
                Err(poisoned) => poisoned.into_inner(),
            };
            system.refresh_cpu_usage();
            system.refresh_memory();
            (
                system.global_cpu_usage(),
                system.used_memory() as f64 / BYTES_PER_GIB,
                system.total_memory() as f64 / BYTES_PER_GIB,
            )
        };

        TelemetrySnapshot {
            cpu_percent,
            ram_used_gb,
            ram_total_gb,
            battery_percent: read_macos_battery_percent(),
        }
    }
}

pub fn parse_pmset_battery_percent(output: &str) -> Option<f32> {
    for line in output.lines() {
        if !line.contains("InternalBattery") {
            continue;
        }
        if let Some(pct_idx) = line.find('%') {
            let prefix = &line[..pct_idx];
            let digits: String = prefix
                .chars()
                .rev()
                .take_while(|c| c.is_ascii_digit())
                .collect::<String>()
                .chars()
                .rev()
                .collect();
            if let Ok(value) = digits.parse::<f32>() {
                if (0.0..=100.0).contains(&value) {
                    return Some(value);
                }
            }
        }
    }
    None
}

#[cfg(target_os = "macos")]
fn read_macos_battery_percent() -> Option<f32> {
    let output = std::process::Command::new("pmset")
        .args(["-g", "batt"])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    parse_pmset_battery_percent(&stdout)
}

#[cfg(not(target_os = "macos"))]
fn read_macos_battery_percent() -> Option<f32> {
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_telemetry_snapshot_reads_positive_ram() {
        let collector = TelemetryCollector::new();
        let snap = collector.snapshot();
        assert!(snap.ram_total_gb > 0.0);
        assert!(snap.ram_used_gb > 0.0);
        assert!(snap.ram_used_gb <= snap.ram_total_gb);
        assert!(snap.cpu_percent >= 0.0);
    }

    #[test]
    fn test_parse_pmset_battery_percent_handles_battery_and_ac() {
        let sample = "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=12345)\t87%; discharging; 4:12 remaining present: true\n";
        assert_eq!(parse_pmset_battery_percent(sample), Some(87.0));
        let desktop = "Now drawing from 'AC Power'\n";
        assert_eq!(parse_pmset_battery_percent(desktop), None);
    }
}

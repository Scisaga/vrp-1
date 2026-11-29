//! Sample anonymous roadside access points from a fixed public road snapshot.
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

use serde_json::json;
use vrp_geo::{Bounds, Config, GeoPoint, Observer, Progress, RoadNetwork, distance_m};

struct MatrixProgress;

impl Observer for MatrixProgress {
    fn progress(&mut self, progress: Progress) {
        if progress.phase == "matrix" && progress.completed.is_multiple_of(100) {
            eprintln!(
                "Road matrix {}/{}",
                progress.completed,
                progress.total.unwrap_or_default()
            );
        }
    }
}

fn sample(
    network: &RoadNetwork,
    center: GeoPoint,
    count: usize,
) -> Result<Vec<GeoPoint>, Box<dyn std::error::Error>> {
    let mut candidates = Vec::new();
    for way in &network.ways {
        if !matches!(
            way.tags.get("highway").map(String::as_str),
            Some("residential" | "unclassified" | "tertiary" | "living_street" | "secondary")
        ) {
            continue;
        }
        for (index, nodes) in way.nodes.windows(2).enumerate() {
            let a = nodes[0].point;
            let b = nodes[1].point;
            let point = GeoPoint {
                lng: (a.lng + b.lng) / 2.0,
                lat: (a.lat + b.lat) / 2.0,
            };
            if (point.lat - center.lat).abs() > 0.045 || (point.lng - center.lng).abs() > 0.06 {
                continue;
            }
            let distance = distance_m(center, point);
            if distance <= 4_000.0 && distance_m(a, b) >= 15.0 {
                let key = (way.id as u64)
                    .wrapping_mul(0x9e3779b97f4a7c15)
                    .wrapping_add((index as u64).wrapping_mul(0xbf58476d1ce4e5b9));
                candidates.push((point, distance, key ^ (key >> 31)));
            }
        }
    }
    let first = candidates
        .iter()
        .min_by(|a, b| a.1.total_cmp(&b.1))
        .ok_or("no road sample within 4 km of the group center")?
        .0;
    candidates.sort_unstable_by_key(|candidate| candidate.2);
    let mut points = vec![first];
    for (point, _, _) in candidates {
        if points.len() >= count {
            break;
        }
        if points
            .iter()
            .all(|&other| distance_m(other, point) >= 110.0)
        {
            points.push(point);
        }
    }
    if points.len() < count {
        return Err(format!("only {} of {count} required samples", points.len()).into());
    }
    Ok(points)
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [pbf, config, city, count, output] = args.as_slice() else {
        return Err("usage: city_industry_points <local.osm.pbf> <config.json> <city> <samples-per-group> <new-output-dir>".into());
    };
    let count: usize = count.parse()?;
    if count == 0 {
        return Err("samples per group must be positive".into());
    }
    let output = Path::new(output);
    if output.exists() {
        return Err("road output directory already exists".into());
    }
    let input: serde_json::Value = serde_json::from_slice(&fs::read(config)?)?;
    let groups: BTreeMap<String, [f64; 2]> =
        serde_json::from_value(input["cities"][city]["groups"].clone())?;
    let centers: Vec<_> = groups
        .values()
        .map(|&[lng, lat]| GeoPoint { lng, lat })
        .collect();
    let started = Instant::now();
    let bounds = Bounds::from_points(&centers)?.expanded_km(24.0)?;
    let network = RoadNetwork::from_pbf(
        &[PathBuf::from(pbf)],
        bounds,
        Config::default(),
        &mut MatrixProgress,
    )?;
    let mut points = Vec::new();
    let mut group_names = Vec::new();
    for ((name, _), center) in groups.iter().zip(centers) {
        let samples =
            sample(&network, center, count).map_err(|error| format!("{name}: {error}"))?;
        group_names.extend(std::iter::repeat_n(name, samples.len()));
        points.extend(samples);
    }
    let matrix = network.matrix(&points, &mut MatrixProgress)?;
    let staging = output.with_extension(format!("stage-{}", std::process::id()));
    fs::create_dir(&staging)?;
    let mut rows = BufWriter::new(File::create(staging.join("roads.u32le"))?);
    let mut missing = 0;
    for entry in matrix.entries {
        let (seconds, metres) = entry.map_or_else(
            || {
                missing += 1;
                (0xffff_fffe_u32, 0xffff_fffe_u32)
            },
            |edge| (edge.duration_s, edge.distance_m),
        );
        rows.write_all(&seconds.to_le_bytes())?;
        rows.write_all(&metres.to_le_bytes())?;
    }
    rows.flush()?;
    drop(rows);
    let locations: Vec<_> = points
        .iter()
        .zip(group_names)
        .zip(matrix.snaps)
        .map(|((point, group), snap)| {
            json!({
                "group": group, "lng": point.lng, "lat": point.lat,
                "snap_m": snap.as_ref().map(|snap| snap.distance_m),
                "osm_way": snap.map(|snap| snap.way_id),
            })
        })
        .collect();
    fs::write(
        staging.join("points.json"),
        serde_json::to_vec(&json!({
            "city": city, "locations": locations, "sources": network.sources,
            "bounds": bounds, "graph_fingerprint": network.fingerprint,
            "attribution": "© OpenStreetMap contributors, Geofabrik extract, ODbL",
            "missing_entries": missing, "prepare_ms": started.elapsed().as_millis(),
        }))?,
    )?;
    fs::rename(staging, output)?;
    println!(
        "{city}: {} locations, {missing} unknown edges",
        points.len()
    );
    Ok(())
}

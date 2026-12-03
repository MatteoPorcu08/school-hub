use crate::{FileMap, hash_file, invalid, is_reparse};
use std::{collections::{BTreeMap, BTreeSet}, fs, io, path::{Path, Component}};
use rayon::prelude::*;

pub fn classify(base: &FileMap, local: &FileMap, remote: &FileMap) -> [Vec<String>; 3] {
    let paths: BTreeSet<_> = base.keys().chain(local.keys()).chain(remote.keys()).collect();
    let mut result = [Vec::new(), Vec::new(), Vec::new()];
    for p in paths {
        let (b, l, r) = (base.get(p), local.get(p), remote.get(p));
        match (l != b, r != b) {
            (true, true) if l != r => result[2].push(p.clone()),
            (true, false) => result[0].push(p.clone()),
            (false, true) => result[1].push(p.clone()),
            _ => {}
        }
    }
    result
}

pub fn selected(root: &Path, paths: &[String], workers: usize) -> io::Result<FileMap> {
    let meta = fs::symlink_metadata(root)?;
    if !meta.is_dir() || is_reparse(&meta) { return Err(invalid("Invalid root")); }
    let pool = rayon::ThreadPoolBuilder::new().num_threads(workers.clamp(1,8)).build()
        .map_err(|e| invalid(e.to_string()))?;
    let pairs: io::Result<Vec<_>> = pool.install(|| paths.par_iter().map(|name| {
        if name.is_empty() || name.contains('\\') || name.contains(':') || name == ".gitattributes"
            || name.split('/').any(|p| p.is_empty() || p == "." || p == ".." || p.eq_ignore_ascii_case(".git")) {
            return Err(invalid("Invalid selected path"));
        }
        let mut path = root.to_path_buf();
        for c in Path::new(name).components() {
            if let Component::Normal(p) = c { path.push(p); }
            else { return Err(invalid("Invalid component")); }
            if is_reparse(&fs::symlink_metadata(&path)?) { return Err(invalid("Reparse point")); }
        }
        Ok((name.clone(), hash_file(&path)?))
    }).collect());
    Ok(pairs?.into_iter().collect::<BTreeMap<_,_>>())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn three_way() {
        let b = FileMap::from([("a".into(),"1".into()),("b".into(),"1".into()),("c".into(),"1".into())]);
        let l = FileMap::from([("a".into(),"2".into()),("c".into(),"2".into())]);
        let r = FileMap::from([("a".into(),"1".into()),("b".into(),"1".into()),("c".into(),"3".into()),("d".into(),"4".into())]);
        assert_eq!(classify(&b,&l,&r), [vec!["a".to_string(),"b".to_string()],vec!["d".to_string()],vec!["c".to_string()]]);
    }
    #[test]
    fn selected_hashes_only_requested_files() {
        let d = tempfile::tempdir().unwrap();
        fs::write(d.path().join("a"),b"abc").unwrap();
        fs::write(d.path().join("b"),b"xyz").unwrap();
        let all = crate::scan(d.path(),2).unwrap();
        let one = selected(d.path(), &["a".into()],2).unwrap();
        assert_eq!(one["a"],all["a"]);
        assert_eq!(one.len(),1);
        assert!(selected(d.path(), &["../a".into()],2).is_err());
    }
}

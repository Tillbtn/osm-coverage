import geopandas as gpd
import pandas as pd
import shapely
from shapely.geometry import Point
import os
import json
import datetime
import osmium
import re
import numpy as np
import tqdm
import argparse
import sys
import difflib

def normalize_street(street):
    s = str(street).lower()
    s = re.sub(r'\(.*?\)', '', s)
    s = s.replace("ß", "ss")
    s = s.replace("v.", "von")
    s = s.replace("bgm.", "bürgermeister")
    s = s.replace("bgm", "bürgermeister")
    s = s.replace("bürgerm.", "bürgermeister")
    s = s.replace("dr.", "doktor")
    s = s.replace("dr", "doktor")
    s = s.replace("pl.", "platz")
    s = s.replace("st.", "sankt")
    s = s.replace("prof.", "professor")
    s = s.replace("geschw.", "geschwister")
    s = s.replace("str.", "strasse") 
    s = s.replace("str ", "strasse ")
    s = s.replace("bauerschaft", "")
    s = s.replace("gerhard-hauptmann", "gerhart-hauptmann")
    s = s.replace(" ", "").replace("-", "").replace(".", "").replace("/", "").replace(",", "")
    return s

def normalize_hnr(hnr):
    # Sub-address separators vary between sources and OSM ("17.1" vs "17/1" vs
    # "17-1" all mean the same building). Collapse them to a single form so they
    # match. They are collapsed, NOT removed, so "17.1" stays distinct from the
    # real house number "171" (avoids false matches).
    h = str(hnr).lower().replace(" ", "").replace(",", "")
    return h.replace("/", ".").replace("-", ".")

def normalize_key(street, hnr):
    s = normalize_street(street)
    return f"{s}{normalize_hnr(hnr)}"

STATES = {
    "nds": { "pbf_file": "niedersachsen-latest.osm.pbf" },
    "nrw": { "pbf_file": "nordrhein-westfalen-latest.osm.pbf" },
    "rlp": { "pbf_file": "rheinland-pfalz-latest.osm.pbf" },
    "bb": { "pbf_file": "brandenburg-latest.osm.pbf" },
    "hh": { "pbf_file": "hamburg-latest.osm.pbf" },
    "he": { "pbf_file": "hessen-latest.osm.pbf" },
    "st": { "pbf_file": "sachsen-anhalt-latest.osm.pbf" },
    "sn": { "pbf_file": "sachsen-latest.osm.pbf" },
    "be": { "pbf_file": "berlin-latest.osm.pbf" },
    "mv": { "pbf_file": "mecklenburg-vorpommern-latest.osm.pbf" }
}

def apply_corrections(alkis_df, corrections_file, state):
    """
    Applies corrections from a JSON file to the ALKIS dataframe.
    """
    # Initialize correction columns if they don't exist
    if 'correction_type' not in alkis_df.columns:
        alkis_df['correction_type'] = None
        alkis_df['correction_type'] = alkis_df['correction_type'].astype('object')
    if 'correction_comment' not in alkis_df.columns:
        alkis_df['correction_comment'] = None
        alkis_df['correction_comment'] = alkis_df['correction_comment'].astype('object')
    if 'original_street' not in alkis_df.columns:
        alkis_df['original_street'] = None
        alkis_df['original_street'] = alkis_df['original_street'].astype('object')
    if 'original_housenumber' not in alkis_df.columns:
        alkis_df['original_housenumber'] = None
        alkis_df['original_housenumber'] = alkis_df['original_housenumber'].astype('object')
    if 'official_report' not in alkis_df.columns:
        alkis_df['official_report'] = False
        alkis_df['official_report'] = alkis_df['official_report'].astype('bool')

    if not os.path.exists(corrections_file):
        return alkis_df
        
    print(f"[{state}] Applying corrections from {corrections_file}...")
    try:
        with open(corrections_file, 'r', encoding='utf-8') as f:
            corrections = json.load(f)
    except Exception as e:
        print(f"[{state}] Error loading corrections file: {e}")
        return alkis_df
        
    count = 0

    # Lookup tables with row positions. The batch updates below are label-based,
    # so every match goes through alkis_df.index[...] first: positions and labels
    # only coincide while the frame carries a RangeIndex, which it does not after
    # the --district filter.
    #
    # alkis_id is not unique: a few addresses occur twice in the ALKIS data, as
    # two points with the same street and housenumber, so each id maps to a list
    # of positions. Only ids the corrections refer to are indexed.
    alkis_id_positions = {}
    wanted_ids = {c[k] for c in corrections for k in ("alkis_id", "reference_alkis_id") if k in c}
    if wanted_ids:
        all_ids = alkis_df['alkis_id'].to_numpy()
        for pos in np.flatnonzero(alkis_df['alkis_id'].isin(wanted_ids).to_numpy()):
            alkis_id_positions.setdefault(all_ids[pos], []).append(pos)

    street_indices = None
    unique_streets = None
    district_values = housenumber_values = geometry_values = None
    if any(c.get("from_street") or c.get("replace_in_street") for c in corrections):
        street_indices = alkis_df.groupby('street').indices
        unique_streets = pd.Series(list(street_indices.keys()))
        # Column arrays, addressed by the positions in street_indices.
        district_values = alkis_df['district'].to_numpy() if 'district' in alkis_df.columns else None
        housenumber_values = alkis_df['housenumber'].to_numpy()
        geometry_values = alkis_df.geometry.to_numpy()

    # Track updates to avoid memory fragmentation from repeated .loc assignments
    update_orig_street = {}
    update_orig_hnr = {}
    update_official = []
    update_type = {}
    update_comment = {}
    update_street = {}
    update_hnr = {}
    update_replace = {} # list of (idx, replace_in, replace_with, tag, comment)

    for corr in tqdm.tqdm(corrections, desc=f"[{state}] Applying Corrections", ascii=True, disable=not sys.stdout.isatty()):
        from_street = corr.get("from_street")
        replace_in_street = corr.get("replace_in_street")
        tag = corr.get("tag", corr.get("type", "corrected"))
        comment = corr.get("comment", None)
        official_report = corr.get("official_report", False)
        
        target_indices = []

        # 1. ID-based correction
        if "alkis_id" in corr:
            a_id = corr["alkis_id"]
            if a_id in alkis_id_positions:
                target_indices = alkis_df.index[alkis_id_positions[a_id]].tolist()

        # 2. from_street correction
        elif from_street:
            if from_street in street_indices:
                base_idx = street_indices[from_street]
                mask = np.ones(len(base_idx), dtype=bool)
                if "city" in corr and district_values is not None:
                    mask &= (district_values[base_idx] == corr["city"])
                if "from_housenumber" in corr:
                    mask &= (housenumber_values[base_idx] == corr["from_housenumber"])
                if "reference_alkis_id" in corr:
                    ref_id = corr["reference_alkis_id"]
                    if ref_id in alkis_id_positions:
                        ref_geom = geometry_values[alkis_id_positions[ref_id][0]]
                        max_dist = corr.get("max_distance", 2000)
                        dists = shapely.distance(geometry_values[base_idx], ref_geom)
                        if alkis_df.crs and alkis_df.crs.is_geographic:
                            mask &= (dists < (max_dist / 111320))
                        else:
                            mask &= (dists <= max_dist)
                    else:
                        mask &= False
                target_indices = alkis_df.index[base_idx[mask]].tolist()

        # 3. replace_in_street correction
        elif replace_in_street:
            match_mask = unique_streets.astype(str).str.contains(replace_in_street, regex=False)
            if match_mask.any():
                base_idx = np.concatenate([street_indices[s] for s in unique_streets[match_mask]])
                if "city" in corr and district_values is not None:
                    base_idx = base_idx[district_values[base_idx] == corr["city"]]
                target_indices = alkis_df.index[base_idx].tolist()

        if not target_indices:
            continue
            
        count += len(target_indices)

        # Collect updates
        for idx in target_indices:
            # Originals
            if pd.isna(alkis_df.at[idx, 'original_street']) and idx not in update_orig_street:
                update_orig_street[idx] = alkis_df.at[idx, 'street']
            if pd.isna(alkis_df.at[idx, 'original_housenumber']) and idx not in update_orig_hnr:
                update_orig_hnr[idx] = alkis_df.at[idx, 'housenumber']
                
            # Official report
            if official_report:
                update_official.append(idx)

            # Values
            if corr.get("ignore"):
                update_type[idx] = 'ignored'
                if comment: update_comment[idx] = comment
            elif corr.get("already_mapped"):
                update_type[idx] = 'already_mapped'
                if comment: update_comment[idx] = comment
            else:
                if "to_street" in corr:
                    update_street[idx] = corr["to_street"]
                    update_type[idx] = tag
                    if comment: update_comment[idx] = comment
                if "to_housenumber" in corr:
                    update_hnr[idx] = corr["to_housenumber"]
                    update_type[idx] = tag
                    if comment: update_comment[idx] = comment
                
                # Replace logic
                if replace_in_street and not "to_street" in corr:
                    replace_with = corr.get("replace_with", "")
                    # Will be applied after batch updates
                    if idx not in update_replace:
                        update_replace[idx] = []
                    update_replace[idx].append((replace_in_street, replace_with, tag, comment))

    # Apply batch updates to avoid fragmentation
    if update_orig_street: alkis_df.loc[list(update_orig_street.keys()), 'original_street'] = list(update_orig_street.values())
    if update_orig_hnr: alkis_df.loc[list(update_orig_hnr.keys()), 'original_housenumber'] = list(update_orig_hnr.values())
    if update_official: alkis_df.loc[update_official, 'official_report'] = True
    if update_type: alkis_df.loc[list(update_type.keys()), 'correction_type'] = list(update_type.values())
    if update_comment: alkis_df.loc[list(update_comment.keys()), 'correction_comment'] = list(update_comment.values())
    if update_street: alkis_df.loc[list(update_street.keys()), 'street'] = list(update_street.values())
    if update_hnr: alkis_df.loc[list(update_hnr.keys()), 'housenumber'] = list(update_hnr.values())

    # Apply replacements iteratively since they depend on current value
    for idx, ops in update_replace.items():
        for replace_in_street, replace_with, tag, comment in ops:
            current_st = alkis_df.at[idx, 'street']
            if isinstance(current_st, str) and replace_in_street in current_st:
                alkis_df.at[idx, 'street'] = current_st.replace(replace_in_street, replace_with)
                alkis_df.at[idx, 'correction_type'] = tag
                if comment: alkis_df.at[idx, 'correction_comment'] = comment

    print(f"[{state}] Applied corrections to {count} rows.")
    return alkis_df

def split_complex_house_numbers(df):
    """
    Splits house numbers with separators (comma, semicolon) into individual rows.
    """
    if df.empty or 'housenumber' not in df.columns:
        return df
        
    # Regex to find separators: , ;
    mask_complex = df['housenumber'].astype(str).str.contains(r'[,;]', regex=True)
    
    if not mask_complex.any():
        return df

    print(f"  Found {mask_complex.sum()} rows with complex house numbers (comma/semicolon) to split.")

    rows_to_split = df[mask_complex]
    clean_rows = df[~mask_complex]
    
    new_data = []
    
    for idx, row in rows_to_split.iterrows():
        hnr = str(row['housenumber'])
        # Replace separators with comma
        hnr_clean = re.sub(r'[;]', ',', hnr)
        parts = [p.strip() for p in hnr_clean.split(',') if p.strip()]
        
        for part in parts:
            new_row = row.copy()
            new_row['housenumber'] = part
            new_data.append(new_row)
            
    if new_data:
        df_split = pd.DataFrame(new_data)
        if isinstance(df, gpd.GeoDataFrame):
             df_split = gpd.GeoDataFrame(df_split, geometry='geometry', crs=df.crs)
        return pd.concat([clean_rows, df_split], ignore_index=True)
        
    return df

def expand_alphanumeric_ranges(df):
    """
    Expands rows with alphanumeric ranges like "11a-c" or "11a-11c".
    """
    if df.empty or 'housenumber' not in df.columns:
        return df

    # Case 1: "11a-c" -> prefix "11", start "a", end "c"
    pattern_short = re.compile(r'^(\d+)([a-zA-Z])\s*-\s*([a-zA-Z])$')
    # Case 2: "11a-11c" -> prefix "11", start "a", end "c"
    pattern_long = re.compile(r'^(\d+)([a-zA-Z])\s*-\s*(\d+)([a-zA-Z])$')
    # Case 3: "11-11c" -> prefix "11", start (implicit), end "c"
    pattern_mixed = re.compile(r'^(\d+)\s*-\s*(\d+)([a-zA-Z])$')

    mask_short = df['housenumber'].astype(str).str.match(pattern_short)
    mask_long = df['housenumber'].astype(str).str.match(pattern_long)
    mask_mixed = df['housenumber'].astype(str).str.match(pattern_mixed)
    
    mask = mask_short | mask_long | mask_mixed
    
    if not mask.any():
        return df
        
    print(f"  Found {mask.sum()} rows with alphanumeric ranges to expand.")
    
    rows_to_expand = df[mask]
    clean_rows = df[~mask]
    
    new_data = []
    
    for idx, row in rows_to_expand.iterrows():
        hnr = str(row['housenumber']).strip()
        
        processed = False

        # Try short pattern
        match = pattern_short.match(hnr)
        if match:
            num = match.group(1)
            start_char = match.group(2)
            end_char = match.group(3)
            
            if ord(start_char) < ord(end_char):
                for i in range(ord(start_char), ord(end_char) + 1):
                    new_row = row.copy()
                    new_row['housenumber'] = f"{num}{chr(i)}"
                    new_data.append(new_row)
                processed = True

        if not processed:
            # Try long pattern
            match = pattern_long.match(hnr)
            if match:
                num1 = match.group(1)
                start_char = match.group(2)
                num2 = match.group(3)
                end_char = match.group(4)
                
                if num1 == num2 and ord(start_char) < ord(end_char):
                     for i in range(ord(start_char), ord(end_char) + 1):
                         new_row = row.copy()
                         new_row['housenumber'] = f"{num1}{chr(i)}"
                         new_data.append(new_row)
                     processed = True

        if not processed:
            # Try mixed pattern
            match = pattern_mixed.match(hnr)
            if match:
                num1 = match.group(1)
                num2 = match.group(2)
                end_char = match.group(3)
                
                if num1 == num2:
                     # Add base number (e.g. 11)
                     new_row = row.copy()
                     new_row['housenumber'] = num1
                     new_data.append(new_row)
                     
                     # Add suffixes (a to end_char)
                     for i in range(ord('a'), ord(end_char) + 1):
                         new_row = row.copy()
                         new_row['housenumber'] = f"{num1}{chr(i)}"
                         new_data.append(new_row)
                     processed = True
        
        # Fallback if regex matched but logic failed
        if not processed:
            new_data.append(row)

    if new_data:
        df_expanded = pd.DataFrame(new_data)
        if isinstance(df, gpd.GeoDataFrame):
             df_expanded = gpd.GeoDataFrame(df_expanded, geometry='geometry', crs=df.crs)
        return pd.concat([clean_rows, df_expanded], ignore_index=True)

    return df


def expand_aachen_addresses(df):
    if df.empty or 'city' not in df.columns or 'housenumber' not in df.columns:
        return df
        
    # Filter for Aachen
    mask_city = df['city'] == 'Aachen'
    if not mask_city.any():
        return df
        
    # Regex to find separators: / , ;
    mask_complex = df['housenumber'].astype(str).str.contains(r'[/,;]', regex=True)
    
    mask = mask_city & mask_complex
    
    if not mask.any():
        return df

    rows_to_split = df[mask]
    clean_rows = df[~mask]
    
    new_data = []
    
    for idx, row in rows_to_split.iterrows():
        hnr = str(row['housenumber'])
        # Replace all separators with one common separator (comma)
        hnr_clean = re.sub(r'[/;]', ',', hnr)
        parts = [p.strip() for p in hnr_clean.split(',') if p.strip()]
        
        for part in parts:
            new_row = row.copy()
            new_row['housenumber'] = part
            new_data.append(new_row)
            
    if new_data:
        df_split = pd.DataFrame(new_data)
        if isinstance(df, gpd.GeoDataFrame):
             df_split = gpd.GeoDataFrame(df_split, geometry='geometry', crs=df.crs)
        return pd.concat([clean_rows, df_split], ignore_index=True)
        
    return df

def expand_address_ranges(df):
    """
    Expands rows with address ranges (e.g., "7-13") into individual rows 
    (7, 9, 11, 13).
    """
    if df.empty or 'housenumber' not in df.columns:
        return df

    # Regex for "123 - 456" or "12-14"
    # Capture groups: 1=Start, 2=End
    range_pattern = re.compile(r'^(\d+)\s*-\s*(\d+)$')

    mask = df['housenumber'].astype(str).str.contains('-', na=False)
    
    if not mask.any():
        return df
    
    print(f"  Found {mask.sum()} rows with ranges to potentially expand.")
    
    df_ranges = df[mask].copy()
    df_clean = df[~mask]

    new_rows = []
    
    for idx, row in df_ranges.iterrows():
        hnr = str(row['housenumber']).strip()
        match = range_pattern.match(hnr)
        
        if match:
            start = int(match.group(1))
            end = int(match.group(2))
                            
            # Determine step
            # If both even or both odd -> step 2
            # If mixed -> step 1
            if (start % 2) == (end % 2):
                step = 2
            else:
                step = 1
                
            for num in range(start, end + 1, step):
                new_row = row.copy()
                new_row['housenumber'] = str(num)
                new_rows.append(new_row)
        else:
            new_rows.append(row)

    if new_rows:
        df_expanded = pd.DataFrame(new_rows)
        if isinstance(df, gpd.GeoDataFrame):
             df_expanded = gpd.GeoDataFrame(df_expanded, geometry='geometry', crs=df.crs)
             
        return pd.concat([df_clean, df_expanded], ignore_index=True)
    
    return df

def pbf_ts_to_local(header_ts):
    """Convert a PBF header timestamp (UTC string like '2025-06-06T20:21:02Z')
    to local Europe/Berlin time, formatted as 'YYYY-MM-DDTHH:MM:SS'.

    osmium returns header tags as strings, so we parse before converting.
    """
    ts = str(header_ts)
    try:
        import zoneinfo
        dt = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
        dt = dt.replace(tzinfo=zoneinfo.ZoneInfo("UTC"))
        return dt.astimezone(zoneinfo.ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%dT%H:%M:%S")
    except (ImportError, ValueError):
        return ts[:19] if len(ts) >= 19 else ts

def replace_atomically(path, write):
    """Call write(tmp_path), then move the result over path.

    A crash or a full disk mid-write leaves the previous file intact instead of
    a truncated one - <st>_history.json cannot be regenerated.
    """
    tmp = f"{path}.tmp"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)  # leftover from a killed run
        write(tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

def write_json_atomically(path, data, **kwargs):
    def write(tmp):
        with open(tmp, 'w') as f:
            json.dump(data, f, **kwargs)
    replace_atomically(path, write)

def main():
    STATES_LIST = ["nds", "nrw", "rlp", "bb", "hh", "he", "st", "sn", "be", "mv"]
    
    ENABLE_FLEXIBLE_PARSING = True
    
    DATA_DIR = "data"
    SITE_DIR = "site/public/states"

    parser = argparse.ArgumentParser(description="Compare ALKIS and OSM data.")
    parser.add_argument("--adjust-history", action="store_true", help="Adjust historical statistics based on the delta from the current run.")
    parser.add_argument("--force", action="store_true", help="Force comparison even if up-to-date.")
    parser.add_argument("--district", type=str, help="Run only for a specific district")
    parser.add_argument("--state", type=str, help="Run only for a specific state")
    args = parser.parse_args()
    
    today = datetime.date.today().isoformat()
    
    found_any = False

    for state in STATES_LIST:
        if args.state and state != args.state.lower():
            continue
        alkis_path = os.path.join(DATA_DIR, state, "alkis.parquet")
        osm_path = os.path.join(DATA_DIR, state, "osm.parquet")
        corrections_file = os.path.join(SITE_DIR, state, f"{state}_alkis_corrections.json")
        history_file = os.path.join(SITE_DIR, state, f"{state}_history.json")
        
        pbf_path = os.path.join(DATA_DIR, state, "osm", STATES[state]["pbf_file"])
        
        if not os.path.exists(alkis_path):
            print(f"[{state}] ALKIS file not found: {alkis_path}. Skipping.")
            continue
        if not os.path.exists(osm_path):
            print(f"[{state}] OSM file not found: {osm_path}. Skipping.")
            continue

        # Consistency guard: the OSM snapshot date is read from the PBF header, but
        # the addresses come from osm.parquet. If 03_import_osm.py did not finish
        # for this state (download failed, corrupt PBF deleted, extraction aborted)
        # the two diverge and we would label stale data with a new timestamp.
        if not os.path.exists(pbf_path):
            if not args.force:
                print(f"[{state}] PBF not found: {pbf_path}. Cannot determine the OSM snapshot date; "
                      f"skipping (re-run 03_import_osm.py, or use --force to label with today's date).")
                found_any = True
                continue
            print(f"[{state}] Warning: PBF not found; --force given, history entry will be dated today.")
        elif os.path.getmtime(osm_path) < os.path.getmtime(pbf_path):
            if not args.force:
                print(f"[{state}] osm.parquet is older than the PBF — 03_import_osm.py did not finish for this state. "
                      f"Skipping to avoid labelling stale OSM data with the new PBF timestamp (--force overrides).")
                found_any = True
                continue
            print(f"[{state}] Warning: osm.parquet is older than the PBF; --force given, proceeding anyway.")
            
        # Optimization: Compare PBF timestamp with the latest history entry
        if not args.force and os.path.exists(history_file) and os.path.exists(pbf_path):
            try:
                reader = osmium.io.Reader(pbf_path)
                header_ts = reader.header().get("osmosis_replication_timestamp")
                reader.close()
                
                if header_ts:
                    pbf_date_str = pbf_ts_to_local(header_ts)
                    with open(history_file, 'r') as f:
                        history_store = json.load(f)
                    
                    if "global" in history_store and history_store["global"]:
                        latest_history_date = history_store["global"][-1].get("date")
                        if latest_history_date == pbf_date_str:
                            print(f"[{state}] PBF timestamp ({pbf_date_str}) matches latest history. Skipping comparison.")
                            found_any = True
                            continue
            except Exception as e:
                print(f"[{state}] Error checking PBF timestamp for optimization: {e}")
            
        found_any = True
        print(f"[{state}] Loading data...")
        try:
           alkis = gpd.read_parquet(alkis_path)
           osm = gpd.read_parquet(osm_path)
        except Exception as e:
           print(f"[{state}] Error loading data: {e}")
           continue

        if 'district' not in alkis.columns:
            alkis['district'] = f"Unknown_{state}"

        if args.district:
            if args.district not in alkis['district'].values:
                continue
            print(f"[{state}] Filtering data for district: {args.district}")
            alkis = alkis[alkis['district'] == args.district].copy()

        # Apply Generic Corrections
        alkis = apply_corrections(alkis, corrections_file, state)

        # Apply KGV Filter (Brandenburg specific)
        FILTER_KGV = True 
        if FILTER_KGV and state == 'bb':
            # Filter addresses containing "Kleingarten" or starting with "KGV/KGA"
            mask_kgv = alkis['street'].str.contains(r'Kleingarten|KGV|KGA', case=False, regex=True, na=False)
            
            if mask_kgv.any():
                print(f"[{state}] Marking {mask_kgv.sum()} KGV/Kleingarten/KGA addresses as ignored.")                
                mask_apply = mask_kgv & alkis['correction_type'].isna()
                if mask_apply.any():
                    # Save original before ignoring
                    if 'original_street' not in alkis.columns:
                        alkis['original_street'] = None
                    if 'original_housenumber' not in alkis.columns:
                        alkis['original_housenumber'] = None

                    mask_no_orig = mask_apply & alkis['original_street'].isna()
                    if mask_no_orig.any():
                         alkis.loc[mask_no_orig, 'original_street'] = alkis.loc[mask_no_orig, 'street']

                    mask_orig_hnr_nan = mask_apply & alkis['original_housenumber'].isna()
                    if mask_orig_hnr_nan.any():
                         alkis.loc[mask_orig_hnr_nan, 'original_housenumber'] = alkis.loc[mask_orig_hnr_nan, 'housenumber']

                    alkis.loc[mask_apply, 'correction_type'] = 'ignored'
                    alkis.loc[mask_apply, 'correction_comment'] = 'Automatisch ignoriert: Kleingarten'

        # Expand Aachen Addresses
        if state == "nrw":
             alkis = expand_aachen_addresses(alkis)
             osm = expand_aachen_addresses(osm)

        if ENABLE_FLEXIBLE_PARSING:
             print(f"[{state}] Applying flexible OSM parsing...")
             osm = split_complex_house_numbers(osm)
             osm = expand_alphanumeric_ranges(osm)

        # Expand Address Ranges (e.g. 7-13 -> 7, 9, 11, 13)
        print(f"[{state}] Expanding address ranges...")
        alkis = expand_address_ranges(alkis)
        osm = expand_address_ranges(osm)

        # Generate Keys
        print(f"[{state}] Generating keys...")
        # alkis
        alkis['street'] = alkis['street'].fillna("").astype(str)
        alkis['housenumber'] = alkis['housenumber'].fillna("").astype(str)
        alkis['key'] = alkis.apply(lambda row: normalize_key(row['street'], row['housenumber']), axis=1)
        
        # osm
        osm['street'] = osm['street'].fillna("").astype(str)
        osm['housenumber'] = osm['housenumber'].fillna("").astype(str)
        
        # Expand OSM if 'housename' exists
        if 'housename' in osm.columns:
            # Create a copy for the extended key
            mask_has_name = osm['housename'].notna() & (osm['housename'] != "")
            
            if mask_has_name.any():
                print(f"[{state}] Exploding {mask_has_name.sum()} OSM rows with housenames for flexible matching...")
                osm_expanded = osm[mask_has_name].copy()
                
                # Update housenumber to include name for the expanded rows
                # Format: "number, name"
                osm_expanded['housenumber'] = osm_expanded['housenumber'] + ", " + osm_expanded['housename']
                
                # Append to original
                osm = pd.concat([osm, osm_expanded], ignore_index=True)

        osm['key'] = osm.apply(lambda row: normalize_key(row['street'], row['housenumber']), axis=1)

        # Align CRS
        if alkis.crs is not None and osm.crs is not None and not alkis.crs.equals(osm.crs):
            #  print(f"[{state}] Reprojecting OSM from {osm.crs} to {alkis.crs}")
             osm = osm.to_crs(alkis.crs)

        # Matching Logic
        print(f"[{state}] Matching...")
        
        alkis['alkis_idx'] = np.arange(len(alkis))
        
        found_indices = set()
        
        # Chunked Matching
        CHUNK_SIZE = 50000
        for i in tqdm.tqdm(range(0, len(alkis), CHUNK_SIZE), desc=f"[{state}] Matching", ascii=True, disable=not sys.stdout.isatty()):
            chunk = alkis.iloc[i : i + CHUNK_SIZE].copy()
            relevant_keys = chunk['key'].unique()
            osm_subset = osm[osm['key'].isin(relevant_keys)]
            
            if osm_subset.empty: continue
                
            merged = gpd.sjoin(
                chunk[['key', 'geometry', 'alkis_idx']],
                osm_subset[['key', 'geometry']],
                how='inner',
                predicate='dwithin',
                distance=150
            )
            
            if merged.empty: continue
                
            valid = merged[merged['key_left'] == merged['key_right']]
            found_indices.update(valid['alkis_idx'].unique())
            
        print(f"[{state}] Valid Matches: {len(found_indices)} / {len(alkis)}")
        
        alkis['found_in_osm'] = alkis['alkis_idx'].isin(found_indices)
        
        # Identify Missing
        missing = alkis[~alkis['found_in_osm']].copy()
        if 'correction_type' in missing.columns:
            missing = missing[~missing['correction_type'].isin(['ignored', 'already_mapped'])]
        
        # Wrong Street Detection
        print(f"[{state}] Identifying 'wrong_street' candidates for {len(missing)} missing addresses...")
        if len(missing) > 0 and len(osm) > 0:
            try:
                # sjoin_nearest with max_distance (chunked to save memory)
                CHUNK_SIZE_WS = 100000
                nn_join_chunks = []
                
                for i in range(0, len(missing), CHUNK_SIZE_WS):
                    m_chunk = missing.iloc[i : i + CHUNK_SIZE_WS]
                    chunk_join = gpd.sjoin_nearest(
                        m_chunk[['geometry', 'alkis_idx', 'street', 'housenumber']], 
                        osm[['geometry', 'street', 'housenumber']], 
                        how='left',
                        distance_col='dist_nn',
                        max_distance=20.0
                    )
                    nn_join_chunks.append(chunk_join)
                    
                nn_join = pd.concat(nn_join_chunks, ignore_index=True)
                
                # Handle duplicates (nearest first - sjoin_nearest already returns nearest, but if multiple equidistant, drop)
                nn_join = nn_join.drop_duplicates(subset=['alkis_idx'], keep='first')
                
                # Filter for matching house numbers but differing street names
                def strip_common(s):
                    for suf in ['strasse', 'weg']:
                        if s.endswith(suf):
                            return s[:-len(suf)]
                    return s

                def classify_wrong_street(row):
                    if pd.isna(row['street_right']):
                        return None
                    
                    s_alkis_orig = str(row['street_left'])
                    s_osm_orig = str(row['street_right'])
                    s_alkis = normalize_street(s_alkis_orig)
                    s_osm = normalize_street(s_osm_orig)
                    h_alkis = normalize_hnr(row['housenumber_left'])
                    h_osm = normalize_hnr(row['housenumber_right'])
                    
                    if h_alkis != h_osm or s_alkis == s_osm:
                        return None
                        
                    core_alkis = strip_common(s_alkis)
                    core_osm = strip_common(s_osm)
                    
                    # 1. Abbreviation with dot
                    has_dot = ('.' in s_alkis_orig) or ('.' in s_osm_orig)
                    if has_dot and (core_alkis in core_osm or core_osm in core_alkis):
                        return 'wrong_street_abbreviation'
                        
                    # 2. Prefix/Suffix (compound/addition like Gewerbestraße-Ost) -> group as abbreviation
                    if (s_alkis.startswith(s_osm) or s_osm.startswith(s_alkis) or 
                        s_alkis.endswith(s_osm) or s_osm.endswith(s_alkis)):
                        if len(s_alkis) > 4 and len(s_osm) > 4:
                            return 'wrong_street_abbreviation'
                            
                    # 3. Typo
                    ratio = difflib.SequenceMatcher(None, s_alkis, s_osm).ratio()
                    if ratio > 0.85:
                        return 'wrong_street_abbreviation' if has_dot else 'wrong_street_typo'
                        
                    return 'wrong_street'
                
                ws_classes = nn_join.apply(classify_wrong_street, axis=1)
                
                mask_wrong_street_join = ws_classes.notna()
                wrong_street_subset = nn_join[mask_wrong_street_join].copy()
                wrong_street_subset['ws_class'] = ws_classes[mask_wrong_street_join]
                
                print(f"[{state}] Found {len(wrong_street_subset)} 'wrong_street' cases.")
                
                # Apply 'wrong_street' correction type to alkis
                # Using map with the exact class instead of a single string
                class_map = wrong_street_subset.set_index('alkis_idx')['ws_class'].to_dict()
                
                # Only apply where we have a mapping
                mask_apply = alkis['alkis_idx'].isin(class_map.keys())
                alkis.loc[mask_apply, 'correction_type'] = alkis.loc[mask_apply, 'alkis_idx'].map(class_map)
                
                # Create a mapping from alkis_idx to the found OSM street
                osm_street_map = wrong_street_subset.set_index('alkis_idx')['street_right'].to_dict()
                
                # Vectorized map approach for speed using alkis_idx
                alkis['osm_street'] = alkis['alkis_idx'].map(osm_street_map)

            except Exception as e:
                print(f"[{state}] Error during wrong_street detection: {e}")
        
        missing = alkis[~alkis['found_in_osm']]
        
        # Export preparation
        if alkis.crs != "EPSG:4326":
            alkis = alkis.to_crs(epsg=4326)
        state_total = len(alkis)
        
        # Identify Missing (global)
        state_missing_df = alkis[~alkis['found_in_osm']]
        if 'correction_type' in alkis.columns:
            state_missing_df = state_missing_df[~state_missing_df['correction_type'].isin(['ignored', 'already_mapped'])]
        state_missing = len(state_missing_df)
        
        state_osm_count = len(osm)
        
        # Directories
        state_out_dir = os.path.join(SITE_DIR, state)
        districts_dir = os.path.join(state_out_dir, "districts")
        os.makedirs(districts_dir, exist_ok=True)
        
        history_file = os.path.join(state_out_dir, f"{state}_history.json")
        districts_file = os.path.join(state_out_dir, f"{state}_districts.json")
        
        # Load History
        history_store = {"global": [], "districts": {}}
        if os.path.exists(history_file):
            try:
                with open(history_file, 'r') as f:
                    history_store = json.load(f)
            except: pass

        # Load ALKIS source freshness (written by 02_extract_alkis.py /
        # fetch_alkis_wfs.py, district-keyed plus a "__state__" state-wide entry)
        alkis_meta = {}
        alkis_meta_file = os.path.join(DATA_DIR, state, "alkis_meta.json")
        if os.path.exists(alkis_meta_file):
            try:
                with open(alkis_meta_file, 'r') as f:
                    alkis_meta = json.load(f)
            except: pass
        state_alkis_date = (alkis_meta.get("__state__") or {}).get("alkis_date")

        # Districts Processing

        # Get OSM Snapshot Timestamp from PBF
        pbf_path = os.path.join("data", state, "osm", STATES[state]["pbf_file"])
        export_date = today 
        try:
             reader = osmium.io.Reader(pbf_path)
             header_ts = reader.header().get("osmosis_replication_timestamp")
             reader.close()
             if header_ts:
                 export_date = pbf_ts_to_local(header_ts)
        except Exception as e:
            print(f"[{state}] Warning: Could not read PBF timestamp: {e}")

        # print(f"Export date: {export_date}")
        districts = alkis['district'].unique()
        
        if args.district:
            existing_districts = []
            if os.path.exists(districts_file):
                try:
                    with open(districts_file, 'r') as f:
                        existing_districts = json.load(f)
                except: pass
            district_list_map = {d["name"]: d for d in existing_districts}
        else:
            district_list_map = {}

        for district in tqdm.tqdm(districts, desc=f"[{state}] Processing Districts", ascii=True, disable=not sys.stdout.isatty()):
            district_alkis = alkis[alkis['district'] == district]
            # Exclude ignored and already_mapped addresses from missing
            district_missing = district_alkis[~district_alkis['found_in_osm']]
            if 'correction_type' in district_alkis.columns:
                 district_missing = district_missing[~district_missing['correction_type'].isin(['ignored', 'already_mapped'])]
            
            d_total = len(district_alkis)
            d_missing = len(district_missing)
            d_coverage = round((d_total - d_missing) / d_total * 100, 1) if d_total > 0 else 100.0
            
            unique_name = f"{district}" 
            
            clean_name = "".join([c if c.isalnum() else "_" for c in str(district)])
            out_filename = f"{clean_name}.geojson" 
            
            # Count corrections
            d_corrections = 0
            d_wrong_street = 0
            d_wrong_street_abbreviation = 0
            d_wrong_street_typo = 0
            if 'correction_type' in district_alkis.columns:
                 # Count corrections that result in a match or are ignored or already_mapped
                 d_corrections = int(((district_alkis['correction_type'].notna() & district_alkis['found_in_osm']) | district_alkis['correction_type'].isin(['ignored', 'already_mapped'])).sum())
                 d_wrong_street = int((district_alkis['correction_type'] == 'wrong_street').sum())
                 d_wrong_street_abbreviation = int((district_alkis['correction_type'] == 'wrong_street_abbreviation').sum())
                 d_wrong_street_typo = int((district_alkis['correction_type'] == 'wrong_street_typo').sum())

            d_stats = {
                "name": unique_name,
                "state": state,
                "district": district,
                "total": d_total,
                "missing": d_missing,
                "coverage": d_coverage,
                "corrections": int(d_corrections),
                "wrong_street": d_wrong_street,
                "wrong_street_abbreviation": d_wrong_street_abbreviation,
                "wrong_street_typo": d_wrong_street_typo,
                "path": f"states/{state}/districts/{out_filename}",
                "filename": out_filename,
                "alkis_date": (alkis_meta.get(district) or {}).get("alkis_date"),
            }
            district_list_map[unique_name] = d_stats
            
            # History
            hist_key = unique_name
            d_hist_entry = {
                "date": export_date,
                "total": d_total,
                "missing": d_missing,
                "coverage": d_coverage,
                "corrections": int(d_corrections),
                "wrong_street": d_wrong_street,
                "wrong_street_abbreviation": d_wrong_street_abbreviation,
                "wrong_street_typo": d_wrong_street_typo
            }
            
            if hist_key not in history_store["districts"]:
                history_store["districts"][hist_key] = []
            
            d_hist = history_store["districts"][hist_key]
            
            # History Adjustment (District)
            if d_hist:
                ref_entry = d_hist[-1]
                
                # Calculate deltas
                delta_total = d_total - ref_entry["total"]
                delta_missing = d_missing - ref_entry["missing"]
                delta_corrections = d_corrections - ref_entry.get("corrections", 0)
                
                #Correction changes should always propagate to past
                if delta_corrections != 0:
                     print(f"      [Auto-Adjust] District '{district}': {delta_corrections} correction change propagated.")
                     for h_entry in d_hist:
                         # 1. Update corrections count
                         current_corrs = h_entry.get("corrections", 0)
                         # Set original_corrections if not present (Snapshot logic)
                         if "original_corrections" not in h_entry: h_entry["original_corrections"] = current_corrs
                         if "corrections" not in h_entry: h_entry["corrections"] = current_corrs

                         h_entry["corrections"] = current_corrs + delta_corrections
                         
                         # 2. Update Missing (symmetric to corrections)
                         h_entry["missing"] -= delta_corrections
                         if h_entry["missing"] < 0: h_entry["missing"] = 0
                         
                         # Recalculate Coverage
                         ht = h_entry["total"]
                         hm = h_entry["missing"]
                         h_entry["coverage"] = round((ht - hm) / ht * 100, 1) if ht > 0 else 100.0

                # Manual Flag
                # Adjusts Total and Missing based on logic shifts (processing changes).
                if args.adjust_history:
                    if ref_entry["date"] != export_date:
                        print(f"      [Info] Adjusting against previous date ({ref_entry['date']}). Today's progress will be flattened to 0 relative to history.")
                    
                    # subtract delta_corrections from delta_missing logic check because we already applied it above.
                    residual_missing = delta_missing + delta_corrections 
                    
                    if delta_total != 0 or residual_missing != 0:
                        print(f"      [Adjust] District '{district}': Delta Total={delta_total}, Residual Delta Missing={residual_missing}")
                        for h_entry in d_hist:
                             h_entry["total"] += delta_total
                             h_entry["missing"] += residual_missing
                             
                             ht = h_entry["total"]
                             hm = h_entry["missing"]
                             h_entry["coverage"] = round((ht - hm) / ht * 100, 1) if ht > 0 else 100.0



            if not d_hist or d_hist[-1]["date"] != export_date:
                d_hist.append(d_hist_entry)
            else:
                d_hist[-1] = d_hist_entry
                
            # GeoJSON Export
            matches_corrected = pd.DataFrame()
            if 'correction_type' in district_alkis.columns:
                # Corrected matches OR explicitly ignored (exclude wrong_street, which are essentially 'missing').
                # An ignored address that is found in OSM after all (e.g. assigned to a new
                # building) is a plain match and is not exported, like any other match.
                is_ignored = district_alkis['correction_type'] == 'ignored'
                matches_corrected = district_alkis[
                    (district_alkis['found_in_osm'] & district_alkis['correction_type'].notna() & ~is_ignored) |
                    (is_ignored & ~district_alkis['found_in_osm'])
                ].copy()
                
                missing_export = district_missing.copy()
                missing_export['matched'] = False
                matches_corrected['matched'] = True
                
                combined_export = pd.concat([missing_export, matches_corrected], ignore_index=True)
            else:
                missing_export = district_missing.copy()
                missing_export['matched'] = False
                combined_export = missing_export
            
            cols_to_export = ['street', 'housenumber', 'geometry', 'matched']
            if 'correction_type' in combined_export.columns:
                cols_to_export.append('correction_type')
            if 'correction_comment' in combined_export.columns:
                cols_to_export.append('correction_comment')
            if 'original_street' in combined_export.columns:
                 cols_to_export.append('original_street')
            if 'original_housenumber' in combined_export.columns:
                 cols_to_export.append('original_housenumber')
            if 'alkis_id' in combined_export.columns:
                 cols_to_export.append('alkis_id')
            if 'official_report' in combined_export.columns:
                 cols_to_export.append('official_report')
            if 'osm_street' in combined_export.columns:
                 cols_to_export.append('osm_street')
                
            final_export = combined_export[cols_to_export]
            
            out_path = os.path.join(districts_dir, out_filename)
            if len(final_export) > 0:
                replace_atomically(out_path, lambda tmp: final_export.to_file(tmp, driver="GeoJSON"))
            else:
                write_json_atomically(out_path, {"type": "FeatureCollection", "features": []})

        # State Global Stats
        if not args.district:
            global_coverage = round((state_total - state_missing) / state_total * 100, 2) if state_total > 0 else 100.0

            global_corrections = 0
            g_wrong_street = 0
            g_wrong_street_abbreviation = 0
            g_wrong_street_typo = 0
            if 'correction_type' in alkis.columns:
                 # Count corrections that result in a match or are ignored or already_mapped
                 global_corrections = int(((alkis['correction_type'].notna() & alkis['found_in_osm']) | alkis['correction_type'].isin(['ignored', 'already_mapped'])).sum())
                 g_wrong_street = int((alkis['correction_type'] == 'wrong_street').sum())
                 g_wrong_street_abbreviation = int((alkis['correction_type'] == 'wrong_street_abbreviation').sum())
                 g_wrong_street_typo = int((alkis['correction_type'] == 'wrong_street_typo').sum())

            g_entry = {
                 "date": export_date,
                 "alkis": state_total,
                 "osm": state_osm_count,
                 "missing": state_missing,
                 "coverage": global_coverage,
                 "corrections": int(global_corrections),
                 "wrong_street": g_wrong_street,
                 "wrong_street_abbreviation": g_wrong_street_abbreviation,
                 "wrong_street_typo": g_wrong_street_typo
            }

            if not history_store["global"] or history_store["global"][-1]["date"] != export_date:
                # History Adjustment (Global)
                if history_store["global"]:
                     ref_entry = history_store["global"][-1]
                     delta_total = state_total - ref_entry["alkis"]
                     delta_missing = state_missing - ref_entry["missing"]
                     delta_corrections = global_corrections - ref_entry.get("corrections", 0)

                     # Unconditional: Propagate Correction Changes
                     if delta_corrections != 0:
                         print(f"[{state}] Correction Propagation: {delta_corrections} changes applied.")
                         for h_entry in history_store["global"]:
                             current_corrs = h_entry.get("corrections", 0)
                             # Set snapshot if missing
                             if "original_corrections" not in h_entry: h_entry["original_corrections"] = current_corrs
                             if "corrections" not in h_entry: h_entry["corrections"] = current_corrs

                             h_entry["corrections"] = current_corrs + delta_corrections

                             h_entry["missing"] -= delta_corrections
                             if h_entry["missing"] < 0: h_entry["missing"] = 0

                             ht = h_entry["alkis"]
                             hm = h_entry["missing"]
                             h_entry["coverage"] = round((ht - hm) / ht * 100, 2) if ht > 0 else 100.0

                     # Manual Flag: Propagate Residual Logic Changes (Total/Missing)
                     if args.adjust_history:
                         if ref_entry["date"] != export_date:
                            print(f"      [Info] Global adjust against previous date ({ref_entry['date']}).")

                         residual_missing = delta_missing + delta_corrections

                         if delta_total != 0 or residual_missing != 0:
                             print(f"[{state}] Global Adjustment (Flag): Delta Total={delta_total}, Residual Delta Missing={residual_missing}")
                             for h_entry in history_store["global"]:
                                 h_entry["alkis"] += delta_total
                                 h_entry["missing"] += residual_missing

                                 ht = h_entry["alkis"]
                                 hm = h_entry["missing"]
                                 h_entry["coverage"] = round((ht - hm) / ht * 100, 2) if ht > 0 else 100.0

                history_store["global"].append(g_entry)
            else:
                # Entry exists for today (we are overwriting it).
                # If adjusting, we still compare against the last entry in the list (which is today's entry before overwrite)
                # This allows correcting a run from earlier today.

                if args.adjust_history and history_store["global"]:
                     ref_entry = history_store["global"][-1]
                     delta_total = state_total - ref_entry["alkis"]
                     delta_missing = state_missing - ref_entry["missing"]
                     delta_corrections = global_corrections - ref_entry.get("corrections", 0)

                     if delta_total != 0 or delta_missing != 0:
                         print(f"[{state}] Global Adjustment (Overwrite): Delta Total={delta_total}, Delta Missing={delta_missing}, Delta Corrections={delta_corrections}")
                         for h_entry in history_store["global"]:
                             h_entry["alkis"] += delta_total
                             h_entry["missing"] += delta_missing

                             if "corrections" in h_entry:
                                 h_entry["corrections"] += delta_corrections
                             else:
                                 h_entry["corrections"] = max(0, delta_corrections)

                             ht = h_entry["alkis"]
                             hm = h_entry["missing"]
                             h_entry["coverage"] = round((ht - hm) / ht * 100, 2) if ht > 0 else 100.0

                history_store["global"][-1] = g_entry

        # Write State Files
        # Surface the state-wide ALKIS export date so the frontend can show it
        # for the state view and as a fallback for districts without their own.
        history_store["alkis_date"] = state_alkis_date
        write_json_atomically(history_file, history_store, indent=2)

        district_list = list(district_list_map.values())
        district_list.sort(key=lambda x: x['name'])
        write_json_atomically(districts_file, district_list, indent=2)

        print(f"Successfully processed {state}!")

    if not found_any:
        print("No data processed.")
    else:
        print("Comparison complete.")

if __name__ == "__main__":
    main()

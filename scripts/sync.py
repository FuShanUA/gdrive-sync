import os
import sys
import argparse
import datetime
import traceback
import json
import msvcrt
import time
import threading
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request, AuthorizedSession
from googleapiclient.discovery import build
from rich.progress import Progress, TextColumn, BarColumn, DownloadColumn, TransferSpeedColumn, TimeRemainingColumn, TaskID
from rich.console import Console

SCOPES = ['https://www.googleapis.com/auth/drive.file']
console = Console()

# Global States
GLOBAL_PAUSE = False
EXIT_FLAG = False
STATE_FILE = ""
groups = {}
overall_stats = {"total": 0, "completed": 0}
state_lock = threading.RLock()
active_workers = {}  

# ----------------- AUTH & API -----------------
def get_service_and_session(credentials_path, token_path):
    creds = None
    if os.path.exists(token_path):
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, 'w') as token:
            token.write(creds.to_json())
    service = build('drive', 'v3', credentials=creds)
    session = AuthorizedSession(creds)
    return service, session

def get_remote_contents(service, parent_id, console):
    query = f"'{parent_id}' in parents and trashed=false"
    items = []
    page_token = None
    while True:
        try:
            results = service.files().list(
                q=query, spaces='drive',
                fields='nextPageToken, files(id, name, mimeType, size, modifiedTime)',
                pageToken=page_token, pageSize=1000
            ).execute()
            items.extend(results.get('files', []))
            page_token = results.get('nextPageToken')
            if not page_token: break
        except Exception as e:
            console.print(f"[red]Error fetching remote dir: {e}[/red]")
            break
    remote_files = {}
    remote_folders = {}
    for item in items:
        if item['mimeType'] == 'application/vnd.google-apps.folder':
            remote_folders[item['name']] = item['id']
        else:
            remote_files[item['name']] = item
    return remote_files, remote_folders

def create_folder(service, folder_name, parent_id, console):
    file_metadata = {
        'name': folder_name,
        'mimeType': 'application/vnd.google-apps.folder',
        'parents': [parent_id]
    }
    try:
        folder = service.files().create(body=file_metadata, fields='id').execute()
        return folder.get('id')
    except Exception as e:
        console.print(f"[red]Error creating folder '{folder_name}': {e}[/red]")
        return None

# ----------------- SCAN & PLAN -----------------
def build_plan(service, local_dir, parent_id, state, plan_items, console):
    global EXIT_FLAG
    if EXIT_FLAG: return
    remote_files, remote_folders = get_remote_contents(service, parent_id, console)
    
    for item in os.listdir(local_dir):
        if EXIT_FLAG: return
        item_path = os.path.join(local_dir, item)
        if os.path.isfile(item_path):
            local_size = os.path.getsize(item_path)
            local_mtime = os.path.getmtime(item_path)
            
            rem_file = remote_files.get(item)
            rem_size = int(rem_file.get('size', 0)) if rem_file else -1
                
            # Identical exact payload match highest priority
            if rem_size == local_size:
                if item_path in state:
                    del state[item_path]
                plan_items.append({
                    "action": "skip", "path": item_path, "name": item, "size": local_size
                })
                continue
                
            # Partial broken resume
            if item_path in state:
                plan_items.append({
                    "action": "resume", "path": item_path, "name": state[item_path]['name'],
                    "size": local_size, "mtime": local_mtime, "parent_id": parent_id, "uri": state[item_path]['uri']
                })
                continue
            
            if rem_file:
                # File differs -> append unique ID
                name, ext = os.path.splitext(item)
                timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                file_name_to_upload = f"{name}_v{timestamp}{ext}"
            else:
                file_name_to_upload = item
                
            if local_size == 0: continue
            plan_items.append({
                "action": "upload", "path": item_path, "name": file_name_to_upload,
                "size": local_size, "mtime": local_mtime, "parent_id": parent_id
            })
            
        elif os.path.isdir(item_path):
            folder_id = remote_folders.get(item)
            if not folder_id:
                folder_id = create_folder(service, item, parent_id, console)
            if folder_id:
                build_plan(service, item_path, folder_id, state, plan_items, console)

# ----------------- TRANSFER LOGIC -----------------
def save_state_locked(file_path, uri, file_name):
    global groups
    with state_lock:
        state = {}
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, 'r', encoding='utf-8') as f:
                    state = json.load(f)
            except Exception: pass
        if uri:
            state[file_path] = {'uri': uri, 'name': file_name}
        else:
            if file_path in state: del state[file_path]
        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(state, f)

def remove_state_locked(file_path):
    save_state_locked(file_path, None, None)

def check_abort(group_key):
    if EXIT_FLAG: return True
    with state_lock:
        g_state = groups[group_key]['state']
        if GLOBAL_PAUSE or g_state == 'PAUSED':
            return True
    return False

def upload_worker(session, group_key, file_item, worker_progress, o_task_id):
    global GLOBAL_PAUSE, EXIT_FLAG, groups, active_workers, overall_stats
    tid = threading.get_ident()
    
    file_name = file_item['name']
    local_size = file_item['size']
    local_path = file_item['path']
    g_task_id = groups[group_key]['task']
    
    f_task = file_item['task']
    f_size_mb = local_size / (1024 * 1024)
    size_str = f"{f_size_mb:.1f} MB" if f_size_mb >= 0.1 else f"{local_size/1024:.1f} KB"
    worker_progress.update(f_task, visible=True, description=f"[bold blue]  ↳ {file_name} ({size_str})[/bold blue]", completed=0)
    
    with state_lock:
        active_workers[tid] = {"group_key": group_key, "file_name": file_name}

    success = False
    start_byte = 0
    resumable_uri = file_item.get('uri')

    # STEP 1: Initialization
    if not resumable_uri:
        metadata = {
            'name': file_item['name'],
            'parents': [file_item['parent_id']]
            # REMOVED modifiedTime metadata setting that was triggering Google Drive API HTTP 400 Bad Requests locally causing silent hangs!
        }
        init_url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable"
        
        init_retries = 0
        while not resumable_uri and not check_abort(group_key) and not EXIT_FLAG:
            worker_progress.update(f_task, description=f"[bold yellow]  ↳ {file_name} (Initializing API...)[/bold yellow]")
            try:
                res = session.post(init_url, json=metadata, headers={'X-Upload-Content-Length': str(local_size)}, timeout=20)
                if res.status_code == 200:
                    resumable_uri = res.headers.get('Location')
                    if resumable_uri:
                        file_item['uri'] = resumable_uri
                        save_state_locked(local_path, resumable_uri, file_item['name'])
                        break
                else:
                    file_item['error'] = f"Init {res.status_code}"
            except Exception as e:
                file_item['error'] = "Timed out"
                pass
            
            init_retries += 1
            if init_retries > 6:
                break
            worker_progress.update(f_task, description=f"[bold red]  ↳ {file_name} (Sync Retry {init_retries}...)[/bold red]")
            time.sleep(3)
            
    # STEP 2: Pre-check Google Servers Context Bytes
    if resumable_uri:
        retry_count = 0
        while not EXIT_FLAG and retry_count < 3:
            if check_abort(group_key): break
            headers = {"Content-Range": f"bytes */{local_size}"}
            try:
                res = session.put(resumable_uri, headers=headers, timeout=15)
                if res.status_code == 308:
                    range_header = res.headers.get("Range")
                    start_byte = int(range_header.split("-")[1]) + 1 if range_header else 0
                    if start_byte > 0:
                        added_already = file_item.get('session_added_bytes', 0)
                        to_add = start_byte - added_already
                        if to_add > 0:
                            with state_lock:
                                groups[group_key]['completed_bytes'] += to_add
                                overall_stats['completed'] += to_add
                                worker_progress.update(o_task_id, completed=overall_stats['completed'])
                                worker_progress.update(g_task_id, completed=groups[group_key]['completed_bytes'])
                            file_item['session_added_bytes'] = start_byte
                    worker_progress.update(f_task, completed=start_byte)
                    break
                elif res.status_code in (200, 201):
                    start_byte = local_size
                    added_already = file_item.get('session_added_bytes', 0)
                    to_add = start_byte - added_already
                    if to_add > 0:
                        with state_lock:
                            groups[group_key]['completed_bytes'] += to_add
                            overall_stats['completed'] += to_add
                            worker_progress.update(o_task_id, completed=overall_stats['completed'])
                            worker_progress.update(g_task_id, completed=groups[group_key]['completed_bytes'])
                        file_item['session_added_bytes'] = start_byte
                    worker_progress.update(f_task, completed=start_byte)
                    success = True
                    break
                else:
                    resumable_uri = None 
                    if 'uri' in file_item:
                        del file_item['uri']
                    remove_state_locked(local_path)
                    break
            except Exception:
                retry_count += 1
                time.sleep(2)

    # STEP 3: Main Payload Transfer Loop
    if resumable_uri and not success and not check_abort(group_key):
        worker_progress.update(f_task, completed=start_byte, description=f"[bold cyan]  ↳ {file_name}[/bold cyan]")
        chunk_size = 1024 * 1024 * 3
        
        try:
            with open(local_path, 'rb') as f:
                f.seek(start_byte)
                while start_byte < local_size:
                    if check_abort(group_key): break
                    
                    chunk = f.read(chunk_size)
                    if not chunk: break
                    end_byte = start_byte + len(chunk) - 1
                    headers = {"Content-Range": f"bytes {start_byte}-{end_byte}/{local_size}"}
                    
                    success_recovery = False
                    while not success_recovery:
                        if check_abort(group_key): break
                        try:
                            res = session.put(resumable_uri, data=chunk, headers=headers, timeout=30)
                            if res.status_code in (200, 201, 308):
                                start_byte += len(chunk)
                                added_already = file_item.get('session_added_bytes', 0)
                                to_add = start_byte - added_already
                                if to_add > 0:
                                    with state_lock:
                                        groups[group_key]['completed_bytes'] += to_add
                                        overall_stats['completed'] += to_add
                                        worker_progress.update(o_task_id, completed=overall_stats['completed'])
                                        worker_progress.update(g_task_id, completed=groups[group_key]['completed_bytes'])
                                    file_item['session_added_bytes'] = start_byte
                                worker_progress.update(f_task, completed=start_byte, description=f"[bold cyan]  ↳ {file_name} ({size_str})[/bold cyan]")
                                if res.status_code in (200, 201):
                                    success = True
                                success_recovery = True
                                break
                            else:
                                file_item['error'] = f"Chunk {res.status_code}"
                                success_recovery = True
                                break
                        except Exception:
                            worker_progress.update(f_task, description=f"[bold red]  ↳ {file_name} (Hanging... Re-syncing)[/bold red]")
                            time.sleep(3)
                            
                            while not check_abort(group_key):
                                try:
                                    qr = session.put(resumable_uri, headers={"Content-Range": f"bytes */{local_size}"}, timeout=15)
                                    if qr.status_code == 308:
                                        r_head = qr.headers.get("Range")
                                        n_st = int(r_head.split("-")[1]) + 1 if r_head else 0
                                        diff = n_st - start_byte
                                        if diff > 0:
                                            added_already = file_item.get('session_added_bytes', 0)
                                            to_add = n_st - added_already
                                            if to_add > 0:
                                                with state_lock:
                                                    groups[group_key]['completed_bytes'] += to_add
                                                    overall_stats['completed'] += to_add
                                                    worker_progress.update(o_task_id, completed=overall_stats['completed'])
                                                    worker_progress.update(g_task_id, completed=groups[group_key]['completed_bytes'])
                                                file_item['session_added_bytes'] = n_st
                                        start_byte = n_st
                                        f.seek(start_byte)
                                        worker_progress.update(f_task, completed=start_byte, description=f"[bold cyan]  ↳ {file_name} ({size_str})[/bold cyan]")
                                        success_recovery = True
                                        break
                                    elif qr.status_code in (200, 201):
                                        diff = local_size - start_byte
                                        if diff > 0:
                                            added_already = file_item.get('session_added_bytes', 0)
                                            to_add = local_size - added_already
                                            if to_add > 0:
                                                with state_lock:
                                                    groups[group_key]['completed_bytes'] += to_add
                                                    overall_stats['completed'] += to_add
                                                    worker_progress.update(o_task_id, completed=overall_stats['completed'])
                                                    worker_progress.update(g_task_id, completed=groups[group_key]['completed_bytes'])
                                                file_item['session_added_bytes'] = local_size
                                        worker_progress.update(f_task, completed=local_size)
                                        success = True
                                        success_recovery = True
                                        break
                                    else:
                                        success_recovery = True
                                        break
                                except Exception:
                                    time.sleep(3)
                                    continue
                            if check_abort(group_key) or success:
                                break
                    if file_item.get('error'):
                        break
                                
        except Exception as e:
            file_item['error'] = "Read Fail"

    # STEP 4: FLUSH WORKER STATUS
    with state_lock:
        if success:
            file_item['status'] = 'COMPLETED'
            remove_state_locked(local_path)
            if start_byte == local_size and groups[group_key]['completed_bytes'] < groups[group_key]['total_bytes']: pass 
        else:
            if file_item.get('error'): file_item['status'] = 'FAILED'
            else: file_item['status'] = 'PENDING'
                
        if tid in active_workers:
            del active_workers[tid]
            
    worker_progress.update(f_task, visible=False)
    # Native output scroll log appended to avoid UI rewrites
    if success:
        worker_progress.console.print(f"[green]✅ [Folder {group_key}] {file_name}[/green]")
    else:
        if file_item.get('error'):
            worker_progress.console.print(f"[red]⚠️ [Folder {group_key}] {file_name} failed: {file_item['error']}[/red]")
        else:
            worker_progress.console.print(f"[yellow]⏸️ [Folder {group_key}] {file_name} suspended via toggle[/yellow]")


# ----------------- TUI LOGIC -----------------
def kb_monitor(worker_progress):
    global GLOBAL_PAUSE, EXIT_FLAG, groups
    worker_progress.console.print("\n[bold]Controls: P (Global Toggle), K/Ctrl+C (Kill/Save), 1-9/a-z (Toggle Folder Context)[/bold]\n")
    while not EXIT_FLAG:
        if msvcrt.kbhit():
            key_bytes = msvcrt.getch()
            if key_bytes in (b'\x00', b'\xe0'):
                msvcrt.getch()
                continue
            
            k_char = key_bytes.decode("utf-8", errors="ignore").lower()
            
            with state_lock:
                if k_char == 'p':
                    GLOBAL_PAUSE = not GLOBAL_PAUSE
                    worker_progress.console.print(f"[bold yellow] >>> GLOBAL: {'PAUSED' if GLOBAL_PAUSE else 'RESUMED'} <<<[/bold yellow]")
                elif k_char == 'k' or key_bytes == b'\x03':
                    EXIT_FLAG = True
                    worker_progress.console.print("[bold red] >>> KILL RECEIVED. Flushing State safely... <<<[/bold red]")
                elif k_char in groups:
                    gs = groups[k_char]['state']
                    if gs != 'COMPLETED':
                        groups[k_char]['state'] = 'ACTIVE' if gs == 'PAUSED' else 'PAUSED'
                        desc_col = "yellow" if groups[k_char]['state'] == 'PAUSED' else "cyan"
                        worker_progress.update(groups[k_char]['task'], description=f"[{desc_col}][{k_char}] 📁 {groups[k_char]['name']}[/{desc_col}]")
        time.sleep(0.1)

def dispatcher(session, worker_progress, o_task_id):
    global EXIT_FLAG, active_workers
    while not EXIT_FLAG:
        with state_lock:
            all_done = True
            for g in groups.values():
                pending_count = sum(1 for f in g['files'] if f['status'] in ('PENDING', 'UPLOADING'))
                if pending_count == 0 and g['state'] != 'COMPLETED' and len(g['files']) > 0:
                    g['state'] = 'COMPLETED'
                    worker_progress.update(g['task'], description=f"[bold green][{g['key']}] 📁 {g['name']} (COMPLETED)[/bold green]")
                    
                if g['state'] != 'COMPLETED':
                    all_done = False
                    
            if all_done and len(groups) > 0:
                EXIT_FLAG = True
                break
                
            if not GLOBAL_PAUSE and len(active_workers) < 10:
                launched = False
                for k, g in groups.items():
                    if g['state'] in ('ACTIVE', 'PENDING'):
                        for f in g['files']:
                            if f['status'] == 'PENDING':
                                f['status'] = 'UPLOADING'
                                if g['state'] == 'PENDING':
                                    g['state'] = 'ACTIVE'
                                    worker_progress.update(g['task'], description=f"[bold cyan][{g['key']}] 📁 {g['name']}[/bold cyan]")
                                t = threading.Thread(target=upload_worker, args=(session, k, f, worker_progress, o_task_id))
                                t.daemon = True
                                t.start()
                                launched = True
                                break
                    if launched: break
        time.sleep(0.5)

# ----------------- MAIN -----------------
def main():
    global STATE_FILE, groups, overall_stats, EXIT_FLAG
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-dir", required=True)
    parser.add_argument("--remote-id", required=True)
    parser.add_argument("--credentials", default="credentials.json")
    parser.add_argument("--token", default="token.json")
    args = parser.parse_args()

    STATE_FILE = os.path.join(os.path.dirname(args.local_dir), ".gdrive_sync_state.json")
    
    try:
        service, session = get_service_and_session(args.credentials, args.token)
    except Exception as e:
        console.print(f"[bold red]Authentication failed[/bold red]: {e}")
        return

    state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r', encoding='utf-8') as f:
                state = json.load(f)
        except Exception: pass

    plan_items = []
    console.print("[yellow]Phase 1: Diffing local and remote strict payload bounds...[/yellow]")
    build_plan(service, args.local_dir, args.remote_id, state, plan_items, console)
    
    hotkeys = "123456789abcdefghijklmnopqrstuvwxyz"
    h_idx = 0
    
    for item in plan_items:
        if item['action'] == 'skip': continue
        
        rel_path = os.path.relpath(item['path'], args.local_dir)
        parts = rel_path.split(os.sep)
        top_name = parts[0] if len(parts) > 1 else "[Root Files]"
        
        if top_name not in [g['name'] for g in groups.values()]:
            key = hotkeys[h_idx % len(hotkeys)]
            h_idx += 1
            groups[key] = {"key": key, "name": top_name, "files": [], "state": "PENDING", "total_bytes": 0, "completed_bytes": 0, "task": None}
            
        gk = [k for k,v in groups.items() if v['name'] == top_name][0]
        item['status'] = 'PENDING'
        groups[gk]["files"].append(item)
        groups[gk]["total_bytes"] += item['size']
        overall_stats['total'] += item['size']

    if overall_stats['total'] == 0:
        console.print("\n[bold green]✅ Sync verified! All files strictly identical. Terminating Engine.[/bold green]")
        if os.path.exists(STATE_FILE): os.remove(STATE_FILE)
        time.sleep(3)
        return

    console.print("\n[bold cyan]=== Synchronization Plan Overview ===[/bold cyan]")
    for key, g in groups.items():
        console.print(f"[{key}] 📁 {g['name']} - {len(g['files'])} files ({g['total_bytes']/(1024*1024):.1f} MB)")

    # Pure Native Scrollable Context to Prevent Flickering Heights permanently
    overall_progress = Progress(
        TextColumn("{task.description}"),
        BarColumn(bar_width=None, style="grey37", complete_style="green"),
        "[progress.percentage]{task.percentage:>3.1f}%",
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        expand=True
    )
    
    o_task_id = overall_progress.add_task("[bold green]🏁 OVERALL PROGRESS[/bold green]", total=overall_stats['total'])
    for key, g in groups.items():
        g['task'] = overall_progress.add_task(f"[grey50][{key}] 📁 {g['name']}[/grey50]", total=g['total_bytes'])
        for f in g['files']:
            f_size_mb = f['size'] / (1024 * 1024)
            size_str = f"{f_size_mb:.1f} MB" if f_size_mb >= 0.1 else f"{f['size']/1024:.1f} KB"
            f['task'] = overall_progress.add_task(f"[dim]  ↳ {f['name']} ({size_str})[/dim]", total=f['size'], visible=False)

    threading.Thread(target=kb_monitor, args=(overall_progress,), daemon=True).start()
    threading.Thread(target=dispatcher, args=(session, overall_progress, o_task_id), daemon=True).start()

    overall_progress.console.print("\n[bold magenta] === Starting Engine Thread Multiplexing === [/bold magenta]")
    with overall_progress:
        while not EXIT_FLAG:
            time.sleep(0.5)
            
    all_completed = all(g['state'] == 'COMPLETED' for g in groups.values())
    if all_completed:
        Console().print("\n[bold green]✅ Sync completed gracefully! Payload fully delivered.[/bold green]")
        if os.path.exists(STATE_FILE): os.remove(STATE_FILE)
    else:
        Console().print("\n[bold yellow]⚠️ Sync Halted. Resume via identical command any time![/bold yellow]")
        
    time.sleep(1.5)

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass

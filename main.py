import os
import uuid
import subprocess
import logging
import threading
import json
import shutil
from flask import Flask, request, jsonify, send_from_directory, render_template, make_response
from werkzeug.utils import secure_filename
from flask_cors import CORS

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__, template_folder='templates')
CORS(app)

# Configuration
UPLOAD_FOLDER = 'uploads'
OUTPUT_FOLDER = 'streams'
ALLOWED_EXTENSIONS = {'mp4', 'mkv', 'mov', 'avi', 'webm'}
MAX_CONTENT_LENGTH = 5 * 1024 * 1024 * 1024 # 5GB max upload size

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

app.config.update({
    'UPLOAD_FOLDER': UPLOAD_FOLDER,
    'OUTPUT_FOLDER': OUTPUT_FOLDER,
    'MAX_CONTENT_LENGTH': MAX_CONTENT_LENGTH
})

def find_subtitle(video_id):
    upload_dir = os.path.join(app.config['UPLOAD_FOLDER'], video_id)
    if not os.path.isdir(upload_dir): return None
    for filename in os.listdir(upload_dir):
        if filename.lower().endswith('.srt'):
            return os.path.join(upload_dir, filename)
    return None

def find_video_file(video_id):
    upload_dir = os.path.join(app.config['UPLOAD_FOLDER'], video_id)
    if not os.path.isdir(upload_dir): return None, None
    for filename in os.listdir(upload_dir):
        if filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS:
            return os.path.join(upload_dir, filename), filename
    return None, None

def srt_to_vtt(srt_content):
    lines = srt_content.strip().splitlines()
    start_index = -1
    for i, line in enumerate(lines):
        if line.strip().isdigit():
            if i + 1 < len(lines) and '-->' in lines[i+1]:
                start_index = i
                break
    
    if start_index == -1:
        return "WEBVTT\n\n"

    relevant_srt_content = "\n".join(lines[start_index:])
    vtt_content = relevant_srt_content.replace(',', '.')
    
    return "WEBVTT\n\n" + vtt_content

def run_command(command):
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, encoding='utf-8')
        for line in process.stdout:
            logger.info(line.strip())
        process.wait()
        if process.returncode != 0:
            raise subprocess.CalledProcessError(process.returncode, command)
        return True
    except Exception as e:
        logger.error(f"Command failed: {' '.join(command)}\nError: {e}")
        return False

def full_video_processing(video_id, model, task):
    logger.info(f"[{video_id}] Starting full processing pipeline with model '{model}' and task '{task}'.")
    video_path, _ = find_video_file(video_id)
    if not video_path:
        logger.error(f"[{video_id}] Video file not found for processing.")
        return

    # Generate Thumbnail
    logger.info(f"[{video_id}] Generating thumbnail.")
    thumbnail_output_dir = os.path.join(app.config['OUTPUT_FOLDER'], video_id)
    os.makedirs(thumbnail_output_dir, exist_ok=True)
    thumbnail_path = os.path.join(thumbnail_output_dir, 'thumbnail.jpg')
    
    if not os.path.exists(thumbnail_path):
        thumb_cmd = [
            'ffmpeg', '-i', video_path, '-ss', '00:00:05.000', 
            '-vframes', '1', '-q:v', '2', thumbnail_path
        ]
        if run_command(thumb_cmd):
            logger.info(f"[{video_id}] Thumbnail generation successful.")
        else:
            logger.error(f"[{video_id}] Thumbnail generation failed.")

    # Handle Subtitles
    if not find_subtitle(video_id):
        logger.info(f"[{video_id}] No user subtitle found. Generating automatically...")
        video_upload_dir = os.path.dirname(video_path)
        subtitle_command = [
            'faster_auto_subtitle', video_path,
            '--model', model,
            '--task', task,
            '--output_type', 'srt',
            '--output_dir', video_upload_dir
        ]
        if not run_command(subtitle_command):
            logger.error(f"[{video_id}] Subtitle generation failed.")
    else:
        logger.info(f"[{video_id}] User-provided subtitle found.")

    # Convert to HLS
    logger.info(f"[{video_id}] Starting HLS conversion.")
    hls_output_dir = os.path.join(app.config['OUTPUT_FOLDER'], video_id, 'hls')
    os.makedirs(hls_output_dir, exist_ok=True)
    hls_playlist = os.path.join(hls_output_dir, 'playlist.m3u8')
    hls_cmd = [
        'ffmpeg', '-i', video_path, '-profile:v', 'baseline', '-level', '3.0',
        '-start_number', '0', '-hls_time', '10', '-hls_list_size', '0',
        '-f', 'hls', hls_playlist
    ]
    if run_command(hls_cmd):
        logger.info(f"[{video_id}] HLS conversion successful.")
    else:
        logger.error(f"[{video_id}] HLS conversion failed.")
    
    logger.info(f"[{video_id}] Full processing pipeline finished.")

def download_and_process_url(video_id, url, model, task):
    logger.info(f"[{video_id}] Starting download from URL: {url}")
    video_upload_dir = os.path.join(app.config['UPLOAD_FOLDER'], video_id)
    
    yt_dlp_command = [
        'yt-dlp',
        '-o', os.path.join(video_upload_dir, '%(title)s.%(ext)s'),
        '-f', 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        '--merge-output-format', 'mp4',
        url
    ]
    
    if run_command(yt_dlp_command):
        logger.info(f"[{video_id}] Download successful.")
        
        # --- FIX: Find the actual filename AFTER download ---
        _, original_filename = find_video_file(video_id)
        if not original_filename:
            logger.error(f"[{video_id}] Could not find downloaded video file.")
            return

        # --- FIX: Write info.json with the correct filename ---
        try:
            with open(os.path.join(video_upload_dir, 'info.json'), 'w') as f:
                json.dump({'model': model, 'task': task, 'original_filename': original_filename}, f)
        except Exception as e:
            logger.error(f"[{video_id}] Could not write info.json after download: {e}")
            return
            
        full_video_processing(video_id, model, task)
    else:
        logger.error(f"[{video_id}] Download failed.")

@app.route('/')
def browser():
    return render_template('browser.html')

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files: return jsonify({'error': 'No file part'}), 400
    file = request.files['file']
    if file.filename == '' or not ('.' in file.filename and file.filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS):
        return jsonify({'error': 'Invalid file or file type'}), 400

    video_id = str(uuid.uuid4())
    video_upload_dir = os.path.join(app.config['UPLOAD_FOLDER'], video_id)
    os.makedirs(video_upload_dir, exist_ok=True)
    
    filename = secure_filename(file.filename)
    file_path = os.path.join(video_upload_dir, filename)
    file.save(file_path)

    if 'subtitle' in request.files:
        subtitle = request.files['subtitle']
        if subtitle.filename != '':
            subtitle.save(os.path.join(video_upload_dir, secure_filename(subtitle.filename)))
    
    model = request.form.get('model', 'large-v3-turbo')
    task = request.form.get('task', 'translate')
    
    try:
        with open(os.path.join(video_upload_dir, 'info.json'), 'w') as f:
            json.dump({'model': model, 'task': task, 'original_filename': filename}, f)
    except Exception as e:
        logger.error(f"[{video_id}] Could not write info.json: {e}")

    threading.Thread(target=full_video_processing, args=(video_id, model, task)).start()
    return jsonify({'status': 'processing', 'id': video_id, 'title': filename})

@app.route('/process-url', methods=['POST'])
def process_url():
    data = request.get_json()
    if not data or 'url' not in data:
        return jsonify({'error': 'URL is required'}), 400

    url = data['url']
    video_id = str(uuid.uuid4())
    video_upload_dir = os.path.join(app.config['UPLOAD_FOLDER'], video_id)
    os.makedirs(video_upload_dir, exist_ok=True)
    os.makedirs(os.path.join(app.config['OUTPUT_FOLDER'], video_id), exist_ok=True)
    
    model = data.get('model', 'large-v3-turbo')
    task = data.get('task', 'translate')
    
    # --- FIX: Removed info.json creation from here ---

    threading.Thread(target=download_and_process_url, args=(video_id, url, model, task)).start()
    return jsonify({'status': 'processing', 'id': video_id, 'title': f'Video from URL: {url[:40]}...'})

@app.route('/delete/<video_id>', methods=['DELETE'])
def delete_video(video_id):
    if '..' in video_id or '/' in video_id:
        return jsonify({'error': 'Invalid video ID'}), 400

    logger.info(f"[{video_id}] Received delete request.")
    upload_dir = os.path.join(app.config['UPLOAD_FOLDER'], video_id)
    stream_dir = os.path.join(app.config['OUTPUT_FOLDER'], video_id)
    
    try:
        if os.path.exists(upload_dir): shutil.rmtree(upload_dir)
        if os.path.exists(stream_dir): shutil.rmtree(stream_dir)
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"[{video_id}] Error deleting video: {e}")
        return jsonify({'error': 'An error occurred during deletion.'}), 500

@app.route('/stream/<video_id>/hls/<path:filename>')
def stream_file(video_id, filename):
    directory = os.path.join(app.config['OUTPUT_FOLDER'], video_id, 'hls')
    return send_from_directory(directory, filename)

@app.route('/thumbnail/<video_id>')
def serve_thumbnail(video_id):
    directory = os.path.join(app.config['OUTPUT_FOLDER'], video_id)
    return send_from_directory(directory, 'thumbnail.jpg')

@app.route('/player/<video_id>')
def player(video_id):
    hls_url = f'/stream/{video_id}/hls/playlist.m3u8'
    subtitle_url = f'/subtitle/{video_id}.vtt' if find_subtitle(video_id) else None
    return render_template('player.html', hls_url=hls_url, subtitle_url=subtitle_url)

@app.route('/videos')
def video_list():
    videos = []
    try:
        all_ids = set(os.listdir(app.config['UPLOAD_FOLDER'])) | set(os.listdir(app.config['OUTPUT_FOLDER']))
        for video_id in sorted(list(all_ids)):
            info_path = os.path.join(app.config['UPLOAD_FOLDER'], video_id, 'info.json')
            hls_path = os.path.join(app.config['OUTPUT_FOLDER'], video_id, 'hls', 'playlist.m3u8')
            thumbnail_path = os.path.join(app.config['OUTPUT_FOLDER'], video_id, 'thumbnail.jpg')
            
            if not os.path.exists(info_path): continue

            try:
                with open(info_path, 'r') as f: info_data = json.load(f)
                
                title = info_data.get('original_filename', 'N/A')
                model_used = info_data.get('model', 'N/A')
                status = "Ready" if os.path.exists(hls_path) else "Processing..."
                thumbnail_url = f'/thumbnail/{video_id}' if os.path.exists(thumbnail_path) else None

                videos.append({ 
                    'id': video_id, 'title': title, 'model': model_used, 'status': status,
                    'player_url': f'/player/{video_id}' if status == "Ready" else None,
                    'thumbnail_url': thumbnail_url
                })
            except (json.JSONDecodeError, FileNotFoundError): continue
    except FileNotFoundError:
        logger.warning("Upload or Output folder not found.")
    return jsonify(videos)

@app.route('/subtitle/<video_id>.vtt')
def serve_vtt_subtitle(video_id):
    subtitle_path = find_subtitle(video_id)
    if not subtitle_path: return "Not Found", 404
    try:
        with open(subtitle_path, 'r', encoding='utf-8', errors='ignore') as f:
            vtt_content = srt_to_vtt(f.read())
        response = make_response(vtt_content)
        response.headers['Content-Type'] = 'text/vtt; charset=utf-8'
        return response
    except Exception as e:
        logger.error(f"Error serving VTT for {video_id}: {e}")
        return "Server Error", 500

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)


# Forked from VibeVoice-ComfyUI (MIT licensed) by Fabio Sarracino
# Modified for Ordo-ComfyUI: updated class name and CATEGORY

import hashlib
import logging
import os

import folder_paths

# Setup logging
logger = logging.getLogger("Ordo")


def _path_inside(dir_path, filename):
    """The file's real path. Raises ValueError when it is outside `dir_path`: a workflow names the
    file, and ComfyUI does not hold it to the dropdown once VALIDATE_INPUTS names the input."""
    root = os.path.realpath(dir_path)
    path = os.path.realpath(os.path.join(root, filename))
    if not path.startswith(root + os.sep):
        raise ValueError(f"{filename!r} is outside the ComfyUI folder")
    return path


class OrdoLoadTextFromFileNode:
    @classmethod
    def INPUT_TYPES(cls):
        all_files = []
        for dir_name in ["input", "output", "temp"]:
            files = cls.get_files_for_directory(dir_name)
            for f in files:
                if f != "No text files found":
                    all_files.append(f"{dir_name}/{f}")

        if not all_files:
            all_files = ["No text files found in any directory"]

        return {
            "required": {
                "file": (sorted(all_files), {
                    "tooltip": "Select a text file to load (format: directory/filename)"
                }),
            }
        }

    @classmethod
    def get_files_for_directory(cls, source_dir):
        if source_dir == "input":
            dir_path = folder_paths.get_input_directory()
        elif source_dir == "output":
            dir_path = folder_paths.get_output_directory()
        elif source_dir == "temp":
            dir_path = folder_paths.get_temp_directory()
        else:
            return []

        # Runs on every /object_info. The output dir is a 9p bind holding thousands of renders, where a
        # stat per entry (os.path.isfile on each name) cost ~22 s for 3,300 files. Filter on the name
        # first, then ask scandir's entry, which answers from the directory listing's file type and
        # only stats when the filesystem did not report one.
        files = []
        try:
            with os.scandir(dir_path) as entries:
                for entry in entries:
                    if entry.name.lower().endswith('.txt') and entry.is_file():
                        files.append(entry.name)
        except Exception as e:
            logger.warning(f"Error listing files in {source_dir}: {e}")

        return files

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("text",)
    FUNCTION = "load_text"
    CATEGORY = "Ordo/TTS"
    DESCRIPTION = "Load text content from a .txt file"

    def load_text(self, file: str):
        try:
            if not file or file == "No text files found in any directory":
                raise Exception("Please select a valid text file.")

            if "/" not in file:
                raise Exception(f"Invalid file format: {file}")

            source_dir, filename = file.split("/", 1)

            if source_dir == "input":
                dir_path = folder_paths.get_input_directory()
            elif source_dir == "output":
                dir_path = folder_paths.get_output_directory()
            elif source_dir == "temp":
                dir_path = folder_paths.get_temp_directory()
            else:
                raise Exception(f"Invalid source directory: {source_dir}")

            file_path = _path_inside(dir_path, filename)

            if not os.path.exists(file_path):
                raise Exception(f"File not found: {file_path}")

            with open(file_path, encoding='utf-8') as f:
                text_content = f.read()

            if not text_content.strip():
                raise Exception("File is empty or contains only whitespace")

            return (text_content,)

        except UnicodeDecodeError as e:
            raise Exception(f"Encoding error reading file: {str(e)}. File may not be UTF-8 encoded.")
        except Exception as e:
            logger.error(f"Failed to load text file: {str(e)}")
            raise Exception(f"Error loading text file: {str(e)}")

    @classmethod
    def IS_CHANGED(cls, file):
        if not file or file == "No text files found in any directory":
            return "no_file"

        if "/" not in file:
            return f"{file}_invalid"

        source_dir, filename = file.split("/", 1)

        if source_dir == "input":
            dir_path = folder_paths.get_input_directory()
        elif source_dir == "output":
            dir_path = folder_paths.get_output_directory()
        elif source_dir == "temp":
            dir_path = folder_paths.get_temp_directory()
        else:
            return f"{file}_invalid_dir"

        try:
            file_path = _path_inside(dir_path, filename)
            if not os.path.exists(file_path):
                return f"{file}_not_found"
            m = hashlib.sha256()
            with open(file_path, 'rb') as f:
                m.update(f.read())
            return m.digest().hex()
        except Exception:
            return f"{file}_error"

    @classmethod
    def VALIDATE_INPUTS(cls, file, **kwargs):
        if not file or file == "No text files found in any directory":
            return "No valid text file selected"

        if "/" not in file:
            return f"Invalid file format: {file}"

        source_dir, filename = file.split("/", 1)

        if source_dir == "input":
            dir_path = folder_paths.get_input_directory()
        elif source_dir == "output":
            dir_path = folder_paths.get_output_directory()
        elif source_dir == "temp":
            dir_path = folder_paths.get_temp_directory()
        else:
            return f"Invalid source directory: {source_dir}"

        try:
            file_path = _path_inside(dir_path, filename)
        except ValueError as e:
            return str(e)
        if not os.path.exists(file_path):
            return f"File not found: {filename} in {source_dir}"

        return True

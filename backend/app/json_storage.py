"""
JSON Storage Adapter Implementation
Maintains compatibility with existing JSON file storage
"""
import os
import json
from typing import List, Dict, Optional, Any
from datetime import datetime
from threading import Lock
from storage_adapter import StorageAdapter


class JSONStorageAdapter(StorageAdapter):
    """
    JSON file-based implementation of StorageAdapter.
    Maintains compatibility with existing energy-matching-data.json format.
    """
    
    def __init__(self, json_path: str = "data/energy-matching-data.json"):
        """
        Initialize JSON storage adapter.
        
        Args:
            json_path: Path to JSON data file
        """
        self.json_path = json_path
        self._lock = Lock()  # Thread-safe file access
        
        # Ensure directory exists
        os.makedirs(os.path.dirname(json_path) if os.path.dirname(json_path) else "data", exist_ok=True)
        
        # Create empty file if it doesn't exist
        if not os.path.exists(json_path):
            self._write_data([])
        
        print(f"✓ JSON storage initialized: {json_path}")
    
    def _read_data(self) -> List[Dict[str, Any]]:
        """Read all records from JSON file"""
        with self._lock:
            try:
                with open(self.json_path, 'r') as f:
                    data = json.load(f)
                    
                    # Handle wrapped structure with "analysis_records" key
                    if isinstance(data, dict) and "analysis_records" in data:
                        return data["analysis_records"]
                    # Handle flat array structure
                    elif isinstance(data, list):
                        return data
                    else:
                        return []
            except (FileNotFoundError, json.JSONDecodeError):
                return []
    
    def _write_data(self, records: List[Dict[str, Any]]) -> None:
        """Write all records to JSON file"""
        with self._lock:
            # Read existing structure to preserve format
            try:
                with open(self.json_path, 'r') as f:
                    existing_data = json.load(f)
                    # If it's wrapped structure, maintain it
                    if isinstance(existing_data, dict) and "analysis_records" in existing_data:
                        wrapped = True
                    else:
                        wrapped = False
            except (FileNotFoundError, json.JSONDecodeError):
                wrapped = False
            
            # Write in appropriate format
            with open(self.json_path, 'w') as f:
                if wrapped:
                    # Maintain wrapped structure
                    output = {
                        "analysis_records": records,
                        "total_records": len(records),
                        "last_updated": datetime.utcnow().isoformat()
                    }
                    json.dump(output, f, indent=2)
                else:
                    # Flat array structure
                    json.dump(records, f, indent=2)
    
    def save_analysis_records(
        self, 
        records: List[Dict[str, Any]], 
        client_id: Optional[str] = None
    ) -> int:
        """Save analysis records to JSON file"""
        try:
            # Add client_id to each record if not present
            effective_client_id = client_id or 'default'
            
            for record in records:
                if 'client_id' not in record:
                    record['client_id'] = effective_client_id
                
                # Add auto-increment ID if not present
                if 'id' not in record:
                    record['id'] = None  # Will be assigned below
                
                # Ensure timestamp
                if 'analysis_timestamp' not in record:
                    record['analysis_timestamp'] = datetime.utcnow().isoformat()
            
            # Read existing data
            all_records = self._read_data()
            
            # Assign IDs to new records
            max_id = max([r.get('id', 0) for r in all_records if r.get('id')] + [0])
            for record in records:
                if record['id'] is None:
                    max_id += 1
                    record['id'] = max_id
            
            # Append new records
            all_records.extend(records)
            
            # Write back
            self._write_data(all_records)
            
            # Return count for this client
            client_count = len([r for r in all_records if r.get('client_id') == effective_client_id])
            return client_count
            
        except Exception as e:
            raise Exception(f"Failed to save records to JSON: {str(e)}")
    
    def get_all_records(
        self, 
        client_id: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """Retrieve all records, optionally filtered"""
        effective_client_id = client_id or 'default'
        
        # Read all records
        all_records = self._read_data()
        
        # Filter by client_id
        records = [r for r in all_records if r.get('client_id') == effective_client_id]
        
        # Apply additional filters if provided
        if filters:
            if 'sort_code' in filters:
                records = [r for r in records if r.get('sort_code') == filters['sort_code']]
            if 'utility' in filters:
                records = [r for r in records if r.get('electric_utility') == filters['utility']]
            if 'solution_type' in filters:
                records = [r for r in records if r.get('solution_type') == filters['solution_type']]
            if 'company_name' in filters:
                company_filter = filters['company_name'].lower()
                records = [r for r in records if company_filter in r.get('company_name', '').lower()]
        
        # Sort by timestamp, most recent first
        records.sort(
            key=lambda r: r.get('analysis_timestamp', ''), 
            reverse=True
        )
        
        return records
    
    def get_record_count(self, client_id: Optional[str] = None) -> int:
        """Get total number of records"""
        effective_client_id = client_id or 'default'
        
        all_records = self._read_data()
        client_records = [r for r in all_records if r.get('client_id') == effective_client_id]
        
        return len(client_records)
    
    def delete_records(
        self, 
        record_ids: List[int],
        client_id: Optional[str] = None
    ) -> int:
        """Delete specific records by ID"""
        try:
            effective_client_id = client_id or 'default'
            
            all_records = self._read_data()
            
            # Filter out records to delete (must match both ID and client_id for security)
            remaining_records = [
                r for r in all_records 
                if not (r.get('id') in record_ids and r.get('client_id') == effective_client_id)
            ]
            
            deleted_count = len(all_records) - len(remaining_records)
            
            # Write back
            self._write_data(remaining_records)
            
            return deleted_count
            
        except Exception as e:
            raise Exception(f"Failed to delete records from JSON: {str(e)}")
    
    def get_unique_sort_codes(self, client_id: Optional[str] = None) -> List[str]:
        """Get list of unique sort codes"""
        effective_client_id = client_id or 'default'
        
        all_records = self._read_data()
        
        # Filter by client and extract sort codes
        sort_codes = set()
        for record in all_records:
            if record.get('client_id') == effective_client_id:
                sort_code = record.get('sort_code')
                if sort_code and sort_code.strip():
                    sort_codes.add(sort_code)
        
        # Return sorted list
        return sorted(list(sort_codes))
    
    def health_check(self) -> bool:
        """Check if JSON file is accessible"""
        try:
            self._read_data()
            return True
        except Exception as e:
            print(f"❌ JSON health check failed: {str(e)}")
            return False

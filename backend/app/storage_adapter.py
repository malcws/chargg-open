"""
Storage Adapter Pattern - Abstract Base Class
Defines the interface for all storage implementations (SQLite, JSON, etc.)
"""
from abc import ABC, abstractmethod
from typing import List, Dict, Optional, Any
from datetime import datetime


class StorageAdapter(ABC):
    """
    Abstract base class for storage adapters.
    All storage implementations must implement these methods.
    """
    
    @abstractmethod
    def save_analysis_records(
        self, 
        records: List[Dict[str, Any]], 
        client_id: Optional[str] = None
    ) -> int:
        """
        Save analysis records to storage.
        
        Args:
            records: List of analysis record dictionaries
            client_id: Optional client ID for multi-tenant isolation
            
        Returns:
            Total number of records in storage after save
        """
        pass
    
    @abstractmethod
    def get_all_records(
        self, 
        client_id: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """
        Retrieve all analysis records, optionally filtered.
        
        Args:
            client_id: Optional client ID for multi-tenant isolation
            filters: Optional dictionary of filter criteria
                    (e.g., {"sort_code": "Q1-2025", "utility": "Eversource"})
            
        Returns:
            List of analysis record dictionaries
        """
        pass
    
    @abstractmethod
    def get_record_count(self, client_id: Optional[str] = None) -> int:
        """
        Get total number of records in storage.
        
        Args:
            client_id: Optional client ID for multi-tenant isolation
            
        Returns:
            Total record count
        """
        pass
    
    @abstractmethod
    def delete_records(
        self, 
        record_ids: List[int],
        client_id: Optional[str] = None
    ) -> int:
        """
        Delete specific records by ID.
        
        Args:
            record_ids: List of record IDs to delete
            client_id: Optional client ID for multi-tenant isolation
            
        Returns:
            Number of records deleted
        """
        pass
    
    @abstractmethod
    def get_unique_sort_codes(self, client_id: Optional[str] = None) -> List[str]:
        """
        Get list of unique sort codes in storage.
        
        Args:
            client_id: Optional client ID for multi-tenant isolation
            
        Returns:
            List of unique sort code strings
        """
        pass
    
    @abstractmethod
    def health_check(self) -> bool:
        """
        Check if storage is accessible and healthy.
        
        Returns:
            True if storage is accessible, False otherwise
        """
        pass

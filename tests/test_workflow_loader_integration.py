#!/usr/bin/env python3
"""
Test WorkflowLoaderWorkerV2 integration with handler system.

Verifies that the workflow loader:
- Discovers handlers dynamically
- Validates methods against handler capabilities
- Properly transforms tasks with protocol/method
"""

import asyncio
import json
from datetime import datetime

from gleitzeit.workers.workflow_loader_worker_v2 import WorkflowLoaderWorkerV2
from gleitzeit.workers.base import WorkerConfig


async def test_protocol_mapping():
    """Test that protocol mappings are built from handlers"""
    print("\n=== Testing Protocol Mapping ===")
    
    # Create worker config
    config = WorkerConfig(
        worker_type="workflow_loader",
        worker_id="test-loader",
        consumer_group="test-group"
    )
    
    # Create loader worker
    loader = WorkflowLoaderWorkerV2(config)
    
    # Check protocol mappings
    print(f"Task type mappings discovered:")
    for task_type, protocol in loader.type_to_protocol.items():
        print(f"  {task_type} -> {protocol}")
    
    # Verify core handlers are mapped
    assert loader.type_to_protocol.get('python') == 'python/v1', "Python handler not mapped"
    assert loader.type_to_protocol.get('timer') == 'timer/v1', "Timer handler not mapped"
    assert loader.type_to_protocol.get('signal') == 'signal/v1', "Signal handler not mapped"
    
    print("✓ Protocol mappings correctly built from handlers")
    
    # Check supported methods
    print(f"\nSupported methods by protocol:")
    for protocol, methods in loader.supported_methods.items():
        print(f"  {protocol}: {', '.join(methods)}")
    
    # Verify methods are discovered
    assert 'python/execute' in loader.supported_methods.get('python/v1', []), "Python methods not discovered"
    assert 'timer/sleep' in loader.supported_methods.get('timer/v1', []), "Timer methods not discovered"
    assert 'signal/wait' in loader.supported_methods.get('signal/v1', []), "Signal methods not discovered"
    
    print("✓ Methods correctly discovered from handlers")


async def test_workflow_validation():
    """Test workflow validation with handler capabilities"""
    print("\n=== Testing Workflow Validation ===")
    
    config = WorkerConfig(worker_type="workflow_loader", worker_id="test-loader", consumer_group="test-group")
    loader = WorkflowLoaderWorkerV2(config)
    
    # Test valid workflow
    valid_workflow = {
        'name': 'test-workflow',
        'tasks': [
            {
                'id': 'task1',
                'protocol': 'python/v1',
                'method': 'python/execute',
                'params': {'code': 'print("hello")'}
            },
            {
                'id': 'task2',
                'protocol': 'timer/v1',
                'method': 'timer/sleep',
                'params': {'duration': 1},
                'dependencies': ['task1']
            },
            {
                'id': 'task3',
                'protocol': 'signal/v1',
                'method': 'signal/wait',
                'params': {'signal_name': 'ready'},
                'dependencies': ['task2']
            }
        ]
    }
    
    errors = loader.validate_workflow(valid_workflow)
    assert len(errors) == 0, f"Valid workflow should have no errors, got: {errors}"
    print("✓ Valid workflow passes validation")
    
    # Test invalid method
    invalid_method_workflow = {
        'name': 'test-workflow',
        'tasks': [
            {
                'id': 'task1',
                'protocol': 'python/v1',
                'method': 'python/invalid_method',  # Invalid method
                'params': {}
            }
        ]
    }
    
    errors = loader.validate_workflow(invalid_method_workflow)
    assert len(errors) > 0, "Should detect invalid method"
    assert any('invalid_method' in err for err in errors), "Should mention invalid method"
    print(f"✓ Invalid method detected: {errors[0]}")
    
    # Test unsupported protocol
    invalid_protocol_workflow = {
        'name': 'test-workflow',
        'tasks': [
            {
                'id': 'task1',
                'protocol': 'unknown/v1',  # Unknown protocol
                'method': 'unknown/execute',
                'params': {}
            }
        ]
    }
    
    errors = loader.validate_workflow(invalid_protocol_workflow)
    assert len(errors) > 0, "Should detect unsupported protocol"
    assert any('unsupported protocol' in err for err in errors), "Should mention unsupported protocol"
    print(f"✓ Unsupported protocol detected: {errors[0]}")


def _loader():
    config = WorkerConfig(worker_type="workflow_loader", worker_id="test-loader", consumer_group="test-group")
    return WorkflowLoaderWorkerV2(config)


async def test_task_transformation():
    """Tasks keep their params; type -> protocol + default method; id -> key"""
    loader = _loader()

    t = await loader.transform_task({'name': 'calc', 'type': 'python', 'params': {'code': 'result = 2 + 2'}}, 'wf-1')
    assert (t['protocol'], t['method']) == ('python/v1', 'python/execute')
    assert t['params'] == {'code': 'result = 2 + 2'}
    assert t['key'] == 'calc' and t['name'] == 'calc'      # user id kept; internal id is a UUID
    assert t['id'] != 'calc'

    t = await loader.transform_task({'name': 'pause', 'type': 'timer', 'params': {'duration': 5}}, 'wf-1')
    assert (t['protocol'], t['method']) == ('timer/v1', 'timer/sleep')
    assert t['params'] == {'duration': 5}

    t = await loader.transform_task({'name': 'sigs', 'type': 'signal', 'method': 'signal/wait_any',
                                     'params': {'signal_names': ['a', 'b']}}, 'wf-1')
    assert (t['protocol'], t['method']) == ('signal/v1', 'signal/wait_any')
    assert t['params']['signal_names'] == ['a', 'b']


async def test_method_selection():
    """Default method per type; an explicit method wins"""
    loader = _loader()
    assert loader._get_method_for_task({'type': 'signal'}, 'signal') == 'signal/wait'
    assert loader._get_method_for_task({'type': 'timer'}, 'timer') == 'timer/sleep'
    assert loader._get_method_for_task({'type': 'python'}, 'python') == 'python/execute'
    assert loader._get_method_for_task({'type': 'signal', 'method': 'signal/wait_all'}, 'signal') == 'signal/wait_all'
    assert loader._get_method_for_task({'type': 'python', 'method': 'python/eval'}, 'python') == 'python/eval'


async def test_complete_workflow_transformation():
    """A multi-handler workflow: dependencies are mapped from ids to internal ids"""
    loader = _loader()
    raw = {
        'name': 'multi-handler-workflow',
        'tasks': [
            {'name': 'compute', 'type': 'python', 'params': {'code': 'result = sum([1, 2, 3])'}},
            {'name': 'wait_a_bit', 'type': 'timer', 'depends_on': ['compute'], 'params': {'duration': 2}},
            {'name': 'wait_signal', 'type': 'signal', 'depends_on': ['wait_a_bit'],
             'params': {'signal_name': 'proceed', 'timeout': 60}},
            {'name': 'eval_result', 'type': 'python', 'method': 'python/eval', 'depends_on': ['wait_signal'],
             'params': {'expression': '6 * 7'}},
        ]
    }
    wf = await loader.transform_workflow(raw, 'test-workflow-123')
    assert loader.validate_workflow(wf) == []                 # as the loader does: transform, then validate
    assert wf['name'] == 'multi-handler-workflow'
    by_key = {t['key']: t for t in wf['tasks']}
    assert set(by_key) == {'compute', 'wait_a_bit', 'wait_signal', 'eval_result'}
    assert by_key['wait_a_bit']['dependencies'] == [by_key['compute']['id']]
    assert by_key['wait_signal']['method'] == 'signal/wait'
    assert by_key['wait_signal']['params'] == {'signal_name': 'proceed', 'timeout': 60}
    assert by_key['eval_result']['method'] == 'python/eval'
    assert by_key['eval_result']['dependencies'] == [by_key['wait_signal']['id']]

async def main():
    """Run all integration tests"""
    print("\n" + "="*50)
    print("   WORKFLOW LOADER INTEGRATION TEST SUITE")
    print("="*50)
    
    try:
        await test_protocol_mapping()
        await test_workflow_validation()
        await test_task_transformation()
        await test_method_selection()
        await test_complete_workflow_transformation()
        
        print("\n" + "="*50)
        print("     ✅ ALL INTEGRATION TESTS PASSED")
        print("="*50 + "\n")
        
    except Exception as e:
        print(f"\n❌ TEST FAILED: {e}")
        import traceback
        traceback.print_exc()
        return 1
    
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(asyncio.run(main()))
